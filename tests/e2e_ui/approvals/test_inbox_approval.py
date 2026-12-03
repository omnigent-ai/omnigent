"""E2E: a pending approval surfaces on the /inbox page and resolves there.

The Inbox page (``web/src/pages/InboxPage.tsx``) gathers every pending
``response.elicitation_request`` across the user's sessions and renders each
as the same ``ApprovalCard`` the chat uses, with a local submit handler that
posts the verdict to the owning session. This test raises a gated-push
approval in a session, navigates to ``/inbox``, asserts the prompt is listed,
approves it from the inbox, and asserts the item drains (the row's pending
count drops to zero, so it falls out of the inbox).

Driven by the same ``approval_session`` fixture as the in-chat card test;
real LLM → nightly + generous timeout.

The second test verifies approval reuse through the real permission hook:
identical retries receive the saved verdict without another inbox card, while
a different command reusing the same elicitation id requires fresh approval.

"""

from __future__ import annotations

import contextlib
import json
import secrets
import threading
from functools import partial

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until

_COMPOSER = "Send a message…"
_APPROVAL_CARD = '[data-testid="approval-card"]'
_INBOX_ITEM = '[data-testid="inbox-item"]'
_AGENT_TURN_TIMEOUT_MS = 120_000

# Re-park stress knobs (test_reused_elicitation_id_requires_approval_only_for_new_request).
# Several cycles, so the regression is exercised more than once.
_REPARK_CYCLES = 3
# The session-list WS (``/v1/sessions/updates``) re-reads and diffs each watched
# session every 4s (``_SESSION_UPDATES_RESCAN_INTERVAL_S``). A re-park can land
# inside one of those ticks: the count reads the same, and the pending revision
# is what tells the Inbox the prompt changed. The tests therefore re-park right
# after the drain, with no settle delay that would let a rescan hide the bounce.
# Inbox-surface and clear assertions ride the WS patch (≤4s rescan) plus a
# snapshot refetch, so allow well past that without masking a real hang.
_REPARK_TIMEOUT_MS = 30_000
# A re-asked prompt must reach the Inbox within a few stream ticks. The reconcile
# that used to recover it runs once a minute, so this bound fails on that path.
_REASK_SHOW_TIMEOUT_MS = 15_000


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    """Return the session snapshot's pending elicitation events (owner view)."""
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def _permission_hook_payload(elicitation_id: str, command: str) -> dict:
    """Build a Claude PermissionRequest hook body that pins a stable id.

    Mirrors the ``omnigent claude`` wrapper's hook subprocess: the
    ``_omnigent_elicitation_id`` is minted once per prompt and re-sent on
    every retry POST, so the server re-parks the SAME elicitation. A plain
    tool name (``Bash``) with no ``requestedSchema`` renders the binary
    Approve/Reject ``ApprovalCard`` (not a form / plan / question card).

    :param elicitation_id: ``elicit_claude_`` + 32 hex chars.
    :param command: The command whose approval is requested.
    :returns: JSON-serializable PermissionRequest payload.
    """
    return {
        "session_id": "claude_sess_e2e",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_use_id": "tool_use_e2e",
        "_omnigent_elicitation_id": elicitation_id,
    }


def _park_permission_hook(
    base_url: str,
    session_id: str,
    elicitation_id: str,
    sink: dict,
    command: str,
) -> None:
    """Long-poll the permission hook in a worker thread; stash the verdict.

    The endpoint parks the elicitation (publishing the SSE the inbox renders)
    and blocks until the web UI delivers a verdict — exactly what the
    real hook subprocess does. Run from a thread so the test thread can drive
    Playwright and click Approve, which is what releases this POST. The
    verdict response (or any error) lands in *sink* for the test thread to
    assert on after the click.

    :param base_url: Live server base URL.
    :param session_id: Owning session id.
    :param elicitation_id: Stable id to (re-)park.
    :param sink: Mutable dict; gets ``"resp"`` (httpx.Response) or
        ``"error"`` (Exception).
    :param command: The command whose approval is requested.
    """
    try:
        sink["resp"] = httpx.post(
            f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
            json=_permission_hook_payload(elicitation_id, command),
            timeout=120.0,
        )
    except Exception as exc:
        # Surfaced to the test thread via the sink rather than crashing a
        # daemon worker whose traceback the test would never see.
        sink["error"] = exc


def _is_parked(base_url: str, session_id: str, elicitation_id: str) -> bool:
    """True once the server snapshot lists *elicitation_id* as pending."""
    return any(
        e.get("elicitation_id") == elicitation_id
        for e in _pending_elicitations(base_url, session_id)
    )


def _settle_after_drain(
    page: Page,
    base_url: str,
    session_id: str,
) -> None:
    """Wait until an approval has drained, without waiting out a stream tick.

    The next park can land inside the same stream tick as the drain. The
    session's pending revision changes on both, so the Inbox still refetches
    the re-asked prompt. Waiting here for a rescan would hide that case.

    :param page: Playwright page (for the card-gone wait).
    :param base_url: Live server base URL.
    :param session_id: Owning session id.
    """
    expect(page.locator(_APPROVAL_CARD)).to_have_count(0, timeout=_REPARK_TIMEOUT_MS)
    poll_until(lambda: not _pending_elicitations(base_url, session_id), timeout_s=30.0)


def _park_in_thread(
    base_url: str,
    session_id: str,
    elicitation_id: str,
    workers: list[threading.Thread],
    *,
    command: str = "git push origin main",
    expect_pending: bool = True,
) -> dict:
    """Start a hook long-poll for *elicitation_id* and wait until it parks.

    :param base_url: Live server base URL.
    :param session_id: Owning session id.
    :param elicitation_id: Stable id to (re-)park.
    :param workers: Thread registry the test drains on teardown.
    :param command: The command whose approval is requested.
    :param expect_pending: Wait for a new card; false for an already-approved retry.
    :returns: The sink dict the worker writes its verdict/error into; it also
        carries the worker thread under ``"thread"`` for the later join.
    """
    sink: dict = {}
    worker = threading.Thread(
        target=_park_permission_hook,
        args=(base_url, session_id, elicitation_id, sink, command),
        daemon=True,
    )
    sink["thread"] = worker
    workers.append(worker)
    worker.start()
    if expect_pending:
        poll_until(partial(_is_parked, base_url, session_id, elicitation_id), timeout_s=30.0)
    return sink


def _assert_allow(sink: dict, label: str) -> None:
    """Join the parked long-poll and assert it returned an ``allow`` verdict.

    :param sink: Sink from :func:`_park_in_thread` (carries ``"thread"``).
    :param label: Phase label for assertion messages, e.g. ``"re-park 2"``.
    """
    sink["thread"].join(timeout=30)
    assert not sink["thread"].is_alive(), f"{label}: hook long-poll never returned after Approve"
    assert "error" not in sink, f"{label}: hook errored: {sink.get('error')!r}"
    assert sink["resp"].status_code == 200, f"{label}: {sink['resp'].text}"
    behavior = sink["resp"].json()["hookSpecificOutput"]["decision"]["behavior"]
    assert behavior == "allow", f"{label}: expected allow, got {behavior!r}"


@pytest.mark.nightly
@pytest.mark.timeout(600)
def test_pending_approval_surfaces_and_resolves_in_inbox(
    page: Page,
    approval_session: tuple[str, str],
) -> None:
    """Gated tool call → /inbox lists the prompt → Approve there → it drains."""
    base_url, session_id = approval_session

    # Raise the approval from the chat surface, then leave it pending.
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Run the command now.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first).to_be_visible(
        timeout=_AGENT_TURN_TIMEOUT_MS
    )
    # Confirm the server is parked before we navigate away.
    poll_until(lambda: bool(_pending_elicitations(base_url, session_id)))

    # The inbox gathers the prompt from the session's snapshot.
    page.goto(f"{base_url}/inbox")
    item = page.locator(_INBOX_ITEM).first
    expect(item).to_be_visible(timeout=30_000)
    card = item.locator(_APPROVAL_CARD)
    expect(card).to_be_visible()
    expect(card.get_by_text("Approval required")).to_be_visible()

    # Approve from the inbox: the verdict routes to the owning session, the
    # server drains the prompt, and the row's pending count drops to zero so
    # the item falls out of the inbox.
    card.get_by_role("button", name="Approve").click()
    poll_until(lambda: not _pending_elicitations(base_url, session_id))
    expect(page.locator(_INBOX_ITEM)).to_have_count(0, timeout=30_000)


@pytest.mark.nightly
@pytest.mark.timeout(600)
def test_reused_elicitation_id_requires_approval_only_for_new_request(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Identical retries reuse approval; a changed request with the same id resurfaces.

    Keep the inbox mounted so its optimistic verdict cache survives. A changed
    command must render a pending card with an Approve button despite sharing
    its id with the previously approved request.
    """
    base_url, session_id = seeded_session

    # One mount, kept for the whole test: the optimistic ``responded`` map is
    # in-memory page state, so a reload between retries would wash out the very
    # stale verdict the regression is about. Navigate once, never reload.
    page.goto(f"{base_url}/inbox")
    expect(page.get_by_text("Nothing waiting on you")).to_be_visible(timeout=_REPARK_TIMEOUT_MS)

    # Reuse one harness id for both retries and later, different requests.
    eid = f"elicit_claude_{secrets.token_hex(16)}"
    command = "git push origin main"
    workers: list[threading.Thread] = []
    try:
        # Initial park + approve: surfaces the card and sets the optimistic
        # "Approved" verdict the later retries must not get stuck behind.
        sink = _park_in_thread(base_url, session_id, eid, workers)
        first = page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')
        expect(first).to_be_visible(timeout=_REPARK_TIMEOUT_MS)
        first.get_by_role("button", name="Approve", exact=True).click()
        _assert_allow(sink, "initial park")
        _settle_after_drain(page, base_url, session_id)

        for cycle in range(_REPARK_CYCLES):
            # A different command must not inherit the saved approval for this id.
            command = f"git push origin review-branch-{cycle}"
            sink = _park_in_thread(base_url, session_id, eid, workers, command=command)
            resurfaced = page.locator(_APPROVAL_CARD)
            expect(resurfaced).to_have_count(1, timeout=_REPARK_TIMEOUT_MS)
            expect(resurfaced).to_have_attribute(
                "data-state", "pending", timeout=_REPARK_TIMEOUT_MS
            )
            expect(resurfaced.get_by_role("button", name="Approve", exact=True)).to_be_visible()

            # Resolve the new request, then wait for the inbox count to drain.
            resurfaced.get_by_role("button", name="Approve", exact=True).click()
            _assert_allow(sink, f"re-park {cycle}")
            _settle_after_drain(page, base_url, session_id)

        retry = _park_in_thread(
            base_url, session_id, eid, workers, command=command, expect_pending=False
        )
        _assert_allow(retry, "identical retry")
        assert not _pending_elicitations(base_url, session_id)
        expect(page.locator(_APPROVAL_CARD)).to_have_count(0)
    finally:
        # Release any still-parked long-poll so its worker thread exits even if
        # an assertion above failed mid-cycle (e.g. the regression timed out
        # with the prompt still parked). Daemon threads + the fixture's session
        # delete are the final backstop.
        for pending in _pending_elicitations(base_url, session_id):
            eid = pending.get("elicitation_id")
            if not eid:
                continue
            with contextlib.suppress(Exception):
                httpx.post(
                    f"{base_url}/v1/sessions/{session_id}/elicitations/{eid}/resolve",
                    json={"action": "decline"},
                    timeout=10.0,
                )
        for worker in workers:
            worker.join(timeout=5)


def _question_hook_payload(question: str, call_id: str) -> dict:
    """A Claude PermissionRequest for ``AskUserQuestion``, which the Inbox renders as a form.

    Each question has its own text, so the form shows which question is waiting. Two
    prompts of the same tool would read the same on the card.

    :param question: The question text, e.g. ``"Which format should the export use?"``.
    :param call_id: Tool-use id, unique per prompt.
    :returns: JSON-serializable PermissionRequest payload.
    """
    return {
        "session_id": f"claude_{call_id}",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": question, "options": ["CSV", "Parquet"]}]},
        "tool_use_id": call_id,
    }


def _park_question_in_thread(
    base_url: str,
    session_id: str,
    question: str,
    call_id: str,
    workers: list[threading.Thread],
) -> dict:
    """Start an AskUserQuestion hook long-poll and wait until its question is parked.

    :param base_url: Live server base URL.
    :param session_id: Owning session id.
    :param question: The question text the form shows.
    :param call_id: Tool-use id for the hook payload.
    :param workers: Thread registry the test drains on teardown.
    :returns: The sink dict the worker writes its verdict/error into, under ``"resp"``/``"error"``,
        with the worker thread under ``"thread"``.
    """
    sink: dict = {}

    def run() -> None:
        try:
            sink["resp"] = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
                json=_question_hook_payload(question, call_id),
                timeout=120.0,
            )
        except Exception as exc:
            sink["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    sink["thread"] = worker
    workers.append(worker)
    worker.start()
    poll_until(
        lambda: any(
            question in json.dumps(p) for p in _pending_elicitations(base_url, session_id)
        ),
        timeout_s=30.0,
    )
    return sink


def _answered_question(sink: dict, question: str, answer: str, label: str) -> None:
    """Join a parked AskUserQuestion hook and assert it was allowed with ``answer``."""
    sink["thread"].join(timeout=30)
    assert not sink["thread"].is_alive(), f"{label}: hook never returned after the answer"
    assert "error" not in sink, f"{label}: hook errored: {sink.get('error')!r}"
    assert sink["resp"].status_code == 200, f"{label}: {sink['resp'].text}"
    decision = sink["resp"].json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow", f"{label}: {decision!r}"
    assert decision["updatedInput"]["answers"] == {question: answer}, f"{label}: {decision!r}"


@pytest.mark.nightly
@pytest.mark.timeout(600)
@pytest.mark.parametrize("answer_via", ["ui", "api"])
def test_inbox_shows_a_question_asked_again_within_one_stream_tick(
    page: Page,
    seeded_session: tuple[str, str],
    answer_via: str,
) -> None:
    """An answered question followed at once by a new one: the Inbox shows the new one.

    The session's count reads 1 before the answer and 1 after the re-ask, so only the
    pending revision tells the Inbox the prompt changed. Without it the Inbox keeps the
    answered question (the API answer) or hides the new one until the minute-long
    reconcile (the Inbox answer). The new question's form must show, and its answer must
    reach the second hook. A stale form that answered the first question would not.
    """
    base_url, session_id = seeded_session
    first_q = "Which format should the export use?"
    second_q = "Ship it behind a flag?"
    page.goto(f"{base_url}/inbox")
    expect(page.get_by_text("Nothing waiting on you")).to_be_visible(timeout=_REPARK_TIMEOUT_MS)
    workers: list[threading.Thread] = []
    try:
        first = _park_question_in_thread(base_url, session_id, first_q, "call_q1", workers)
        item = page.locator(_INBOX_ITEM).first
        form = item.locator('[data-testid="ask-user-question-form"]')
        expect(form.get_by_text(first_q)).to_be_visible(timeout=_REPARK_TIMEOUT_MS)
        if answer_via == "ui":
            form.get_by_role("radio", name="Parquet").check()
            form.locator('[data-testid="ask-user-question-submit"]').click()
        else:
            first_id = _pending_elicitations(base_url, session_id)[0]["elicitation_id"]
            resp = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/elicitations/{first_id}/resolve",
                json={"action": "accept", "content": {first_q: "Parquet"}},
                timeout=10.0,
            )
            assert resp.status_code == 202, resp.text
        _answered_question(first, first_q, "Parquet", "answered question")

        # No settle: the next question parks while the drain is still inside the same tick.
        second = _park_question_in_thread(base_url, session_id, second_q, "call_q2", workers)
        expect(item.get_by_text(second_q)).to_be_visible(timeout=_REASK_SHOW_TIMEOUT_MS)
        expect(item.get_by_text(first_q)).to_have_count(0)
        form = item.locator('[data-testid="ask-user-question-form"]')
        form.get_by_role("radio", name="CSV").check()
        form.locator('[data-testid="ask-user-question-submit"]').click()
        _answered_question(second, second_q, "CSV", "re-asked question")
        expect(page.locator(_INBOX_ITEM)).to_have_count(0, timeout=_REPARK_TIMEOUT_MS)
    finally:
        for pending in _pending_elicitations(base_url, session_id):
            eid = pending.get("elicitation_id")
            if not eid:
                continue
            with contextlib.suppress(Exception):
                httpx.post(
                    f"{base_url}/v1/sessions/{session_id}/elicitations/{eid}/resolve",
                    json={"action": "decline"},
                    timeout=10.0,
                )
        for worker in workers:
            worker.join(timeout=5)
