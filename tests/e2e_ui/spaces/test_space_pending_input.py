"""E2E: a space answers the viewer's pending input with the session's own prompt.

A space can't see or send an answer (``sessions.pendingInput`` /
``sessions.showPendingInput``, ``web/src/spaces/host/SpacePendingInputPopover.tsx``):
it asks the host to show the session's own question or approval beside a button,
and the host resolves it through the same path as the Inbox. This drives that
across the real server, the space iframe's SDK bridge and the Inbox page, which
unit tests fake: a Where was I? space created from its template offers Answer for
two waiting sessions (a question and a ``git push`` approval), each is answered
from the space, the waiting hook gets the answer and the Inbox drains, and an
answer given in the Inbox clears the space's card.

Prompts are parked through the permission hook, as the Inbox tests do, on a
dedicated server with the ``spaces`` feature on; no LLM runs.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import FrameLocator, Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_APPROVAL_CARD = '[data-testid="approval-card"]'
_FORM = '[data-testid="ask-user-question-form"]'
_SUBMIT = '[data-testid="ask-user-question-submit"]'
_INBOX_ITEM = '[data-testid="inbox-item"]'
_POPOVER = '[data-testid="space-pending-input-popover"]'
_QUESTION_TITLE = "Pick the export format"
_PERMISSION_TITLE = "Push the release branch"
_FORMAT_QUESTION = "Which format should the export use?"
_FLAG_QUESTION = "Ship it behind a flag?"
_UI_MS = 20_000
# A re-asked question must reach the space within a few stream ticks. Keep this bound below
# the minute-long list reconciliation, so a pass means the stream delivered the re-asked question.
_REASK_SHOW_TIMEOUT_MS = 15_000
# Set to a directory to save the task-row screenshot.
_SHOTS = os.environ.get("SPACE_TEMPLATE_SHOTS")


def _session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def _pending(base: str, session_id: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def _park(base: str, session_id: str, payload: dict) -> tuple[threading.Thread, dict]:
    """Hold a permission-hook prompt open in a thread until it is answered."""
    sink: dict = {}

    def run() -> None:
        try:
            sink["resp"] = httpx.post(
                f"{base}/v1/sessions/{session_id}/hooks/permission-request",
                json=payload,
                timeout=180.0,
            )
        except Exception as exc:  # surfaced on the test thread
            sink["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    poll_until(lambda: bool(_pending(base, session_id)), timeout_s=30.0)
    return thread, sink


def _hook(tool_name: str, tool_input: dict, call_id: str) -> dict:
    return {
        "session_id": f"claude_{call_id}",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_use_id": call_id,
    }


def _question(text: str, call_id: str) -> dict:
    return _hook(
        "AskUserQuestion",
        {"questions": [{"question": text, "options": ["CSV", "Parquet"]}]},
        call_id,
    )


def _answered(thread: threading.Thread, sink: dict) -> dict:
    thread.join(timeout=30)
    assert "error" not in sink, sink.get("error")
    assert sink["resp"].status_code == 200, sink["resp"].text
    return sink["resp"].json()


def _create_where_was_i(page: Page, base: str) -> str:
    """Make the space from its template, as a viewer would, and return its ID."""
    before = {
        s["id"] for s in httpx.get(f"{base}/v1/spaces", timeout=10.0).json().get("items", [])
    }
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    page.get_by_role("button", name="Where was I?").click()
    page.get_by_role("button", name="Use template").click()

    def space_id() -> str | None:
        items = httpx.get(f"{base}/v1/spaces", timeout=10.0).json().get("items", [])
        return next(
            (s["id"] for s in items if s.get("name") == "Where was I?" and s["id"] not in before),
            None,
        )

    poll_until(lambda: space_id() is not None, timeout_s=30.0)
    return str(space_id())


def _write_scan(base: str, space_id: str, value: dict, operation_id: str = "seedscan0001") -> None:
    """Write a scan result to the radar record, as the space's session would."""

    def published() -> str | None:
        resp = httpx.get(f"{base}/v1/spaces/{space_id}/content", timeout=10.0)
        return resp.json().get("revision_id") if resp.status_code == 200 else None

    poll_until(lambda: published() is not None, timeout_s=30.0)
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": "seed-scan",
            "revision_id": published(),
            "method": "data.v1.create",
            "params": {
                "collection": "radar",
                "id": "current",
                "value": value,
                "operation_id": operation_id,
            },
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.text


def _seed_scan(
    base: str,
    space_id: str,
    question_id: str,
    permission_id: str,
    operation_id: str = "seedscan0001",
) -> None:
    """Write the scan result the space's session would write, naming both sessions."""
    value = {
        "scanned_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "window_days": 3,
        "sessions_read": 2,
        "headline": "One change in flight",
        "tasks": [
            {
                "id": "export",
                "title": "Export to Parquet",
                "summary": "Adds a Parquet export next to CSV.",
                "state": "active",
                "stage": "pre_pr",
                "session_ids": [question_id, permission_id],
            }
        ],
        "sessions": [
            {
                "id": question_id,
                "title": _QUESTION_TITLE,
                "task": "export",
                "why": "Asked a format",
            },
            {
                "id": permission_id,
                "title": _PERMISSION_TITLE,
                "task": "export",
                "why": "Wants to push",
            },
        ],
    }
    _write_scan(base, space_id, value, operation_id)


def _when_armed(popover) -> None:
    """Wait out the popover's quiet interval: it ignores presses until nothing has changed."""
    cards = popover.locator('[data-testid="space-pending-input-cards"]')
    expect(cards).to_have_attribute("data-armed", "", timeout=_UI_MS)


def _card(frame: FrameLocator, title: str):
    """A session's row under its change on the default timeline, with its Answer control."""
    return frame.locator(".tl-session").filter(has_text=title).first


@pytest.mark.timeout(400)
def test_space_answers_pending_input_and_follows_the_inbox(page: Page, spaces_server: str) -> None:
    base = spaces_server
    question_id = _session(base)
    permission_id = _session(base)
    inbox = page.context.new_page()
    inbox.goto(f"{base}/inbox")

    space_id = _create_where_was_i(page, base)
    _seed_scan(base, space_id, question_id, permission_id)
    page.goto(f"{base}/space/{space_id}")
    # The space document sits inside the host document that carries its frame policy.
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.get_by_text(_QUESTION_TITLE).first).to_be_visible(timeout=_UI_MS)

    # Live status asks once whether the space may see the viewer's sessions.
    frame.get_by_role("button", name="Show live status").click()
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    question, question_sink = _park(base, question_id, _question(_FORMAT_QUESTION, "call_q1"))
    push, push_sink = _park(
        base,
        permission_id,
        _hook("Bash", {"command": "git push origin release"}, "call_push"),
    )
    question_card = _card(frame, _QUESTION_TITLE)
    push_card = _card(frame, _PERMISSION_TITLE)
    # Answer comes from Omnigent's report of waiting sessions. (The card's status line comes
    # from the space's own poll; these runner-less sessions read as idle there.)
    for card in (question_card, push_card):
        expect(card.get_by_role("button", name="Answer")).to_be_visible(timeout=_UI_MS)
    expect(inbox.locator(_INBOX_ITEM)).to_have_count(2, timeout=_UI_MS)

    # The question: Answer shows the session's own form beside the card.
    question_card.get_by_role("button", name="Answer").click()
    popover = page.locator(_POPOVER)
    form = popover.locator(_FORM)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)
    form.get_by_role("radio", name="Parquet").check()
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    verdict = _answered(question, question_sink)["hookSpecificOutput"]["decision"]
    assert verdict["behavior"] == "allow", verdict
    assert verdict["updatedInput"]["answers"] == {_FORMAT_QUESTION: "Parquet"}, verdict
    poll_until(lambda: not _pending(base, question_id), timeout_s=15.0)
    expect(popover).to_be_hidden(timeout=10_000)
    expect(question_card.get_by_role("button", name="Answer")).to_have_count(0, timeout=10_000)
    expect(inbox.locator(_INBOX_ITEM)).to_have_count(1, timeout=_UI_MS)

    # The approval: approving from the space drains the Inbox and allows the hook.
    push_card.get_by_role("button", name="Answer").click()
    approval = popover.locator(_APPROVAL_CARD).first
    expect(approval.get_by_text("git push origin release")).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)
    approval.get_by_role("button", name="Approve", exact=True).click()
    decision = _answered(push, push_sink)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow", decision
    expect(inbox.locator(_INBOX_ITEM)).to_have_count(0, timeout=_UI_MS)
    expect(push_card.get_by_role("button", name="Answer")).to_have_count(0, timeout=10_000)

    # Reverse: a new question answered in the Inbox clears the space's card.
    again, again_sink = _park(base, question_id, _question(_FLAG_QUESTION, "call_q2"))
    expect(question_card.get_by_role("button", name="Answer")).to_be_visible(timeout=_UI_MS)
    # The Inbox that was open through the first question shows the new one, not that answer.
    inbox_form = inbox.locator(_INBOX_ITEM).locator(_FORM).first
    expect(inbox_form.get_by_text(_FLAG_QUESTION)).to_be_visible(timeout=_UI_MS)
    inbox_form.get_by_role("radio", name="CSV").check()
    inbox_form.locator(_SUBMIT).click()
    again_verdict = _answered(again, again_sink)["hookSpecificOutput"]["decision"]
    assert again_verdict["behavior"] == "allow", again_verdict
    assert again_verdict["updatedInput"]["answers"] == {_FLAG_QUESTION: "CSV"}, again_verdict
    expect(question_card.get_by_role("button", name="Answer")).to_have_count(0, timeout=10_000)


_TASK_TITLE = "Export to Parquet"
_TASK_ROW = ".tl-item"


@pytest.mark.timeout(300)
def test_task_row_answers_a_waiting_session_without_a_why_note(
    page: Page, spaces_server: str
) -> None:
    """A waiting session in a task row gets Answer even when the scan gives it no reason."""
    base = spaces_server
    session_id = _session(base)
    space_id = _create_where_was_i(page, base)
    _write_scan(
        base,
        space_id,
        {
            "scanned_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "window_days": 3,
            "sessions_read": 1,
            "headline": "One question in flight",
            "tasks": [
                {
                    "id": "export",
                    "title": _TASK_TITLE,
                    "summary": "Adds a Parquet export next to CSV.",
                    "state": "active",
                    "stage": "pre_pr",
                    "session_ids": [session_id],
                }
            ],
            # No "why": the session is listed in its task row only.
            "sessions": [{"id": session_id, "title": _QUESTION_TITLE, "task": "export"}],
        },
    )
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe#space")
    expect(frame.get_by_text(_TASK_TITLE).first).to_be_visible(timeout=_UI_MS)

    frame.get_by_role("button", name="Show live status").click()
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    thread, sink = _park(base, session_id, _question(_FORMAT_QUESTION, "call_row"))
    row = frame.locator(_TASK_ROW).filter(has_text=_TASK_TITLE).first
    answer = row.get_by_role("button", name="Answer", exact=True)
    expect(answer).to_be_visible(timeout=_UI_MS)
    if _SHOTS:
        page.screenshot(path=str(Path(_SHOTS) / "where-was-i-task-row-answer.png"))

    answer.click()
    popover = page.locator(_POPOVER)
    form = popover.locator(_FORM)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)
    form.get_by_role("radio", name="Parquet").check()
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    verdict = _answered(thread, sink)["hookSpecificOutput"]["decision"]
    assert verdict["behavior"] == "allow", verdict
    assert verdict["updatedInput"]["answers"] == {_FORMAT_QUESTION: "Parquet"}, verdict
    expect(answer).to_have_count(0, timeout=10_000)


@pytest.mark.timeout(400)
def test_space_card_follows_a_question_asked_again_within_one_tick(
    page: Page, spaces_server: str
) -> None:
    """A question answered from the space, then asked again at once: the space offers the new one.

    The session's count reads 1 before the answer and 1 after the re-ask, so the space's
    card has to be keyed on the pending revision. Otherwise the card keeps the answered
    question, or offers nothing for the new one until the minute-long reconcile.
    """
    base = spaces_server
    question_id = _session(base)
    other_id = _session(base)
    space_id = _create_where_was_i(page, base)
    _seed_scan(base, space_id, question_id, other_id, operation_id="seedscan0002")
    page.goto(f"{base}/space/{space_id}")
    # The space document sits inside the host document that carries its frame policy.
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.get_by_text(_QUESTION_TITLE).first).to_be_visible(timeout=_UI_MS)

    frame.get_by_role("button", name="Show live status").click()
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    question, question_sink = _park(base, question_id, _question(_FORMAT_QUESTION, "call_q1"))
    card = _card(frame, _QUESTION_TITLE)
    expect(card.get_by_role("button", name="Answer")).to_be_visible(timeout=_UI_MS)
    card.get_by_role("button", name="Answer").click()
    popover = page.locator(_POPOVER)
    form = popover.locator(_FORM)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)
    form.get_by_role("radio", name="Parquet").check()
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    first = _answered(question, question_sink)["hookSpecificOutput"]["decision"]
    assert first["behavior"] == "allow", first

    # Ask again at once: no settle, so the drain and the new prompt share one stream tick.
    again, again_sink = _park(base, question_id, _question(_FLAG_QUESTION, "call_q2"))
    expect(card.get_by_role("button", name="Answer")).to_be_visible(timeout=_REASK_SHOW_TIMEOUT_MS)
    card.get_by_role("button", name="Answer").click()
    expect(form.get_by_text(_FLAG_QUESTION)).to_be_visible(timeout=_UI_MS)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_have_count(0)
    _when_armed(popover)
    form.get_by_role("radio", name="CSV").check()
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    verdict = _answered(again, again_sink)["hookSpecificOutput"]["decision"]
    assert verdict["behavior"] == "allow", verdict
    assert verdict["updatedInput"]["answers"] == {_FLAG_QUESTION: "CSV"}, verdict


@pytest.mark.timeout(300)
def test_answer_sheet_returns_focus_to_its_card(page: Page, spaces_server: str) -> None:
    """Escape closes the answer sheet without answering and puts focus back on its Answer button;
    answering it hands focus to the space frame, since the button leaves with the question."""
    base = spaces_server
    question_id = _session(base)
    space_id = _create_where_was_i(page, base)
    _seed_scan(base, space_id, question_id, _session(base))
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.get_by_text(_QUESTION_TITLE).first).to_be_visible(timeout=_UI_MS)
    frame.get_by_role("button", name="Show live status").click()
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    question, question_sink = _park(base, question_id, _question(_FORMAT_QUESTION, "call_focus_1"))
    answer = _card(frame, _QUESTION_TITLE).get_by_role("button", name="Answer")
    expect(answer).to_be_visible(timeout=_UI_MS)
    answer.click()
    popover = page.locator(_POPOVER)
    expect(popover).to_be_visible(timeout=_UI_MS)

    page.keyboard.press("Escape")
    expect(popover).to_be_hidden(timeout=10_000)
    expect(answer).to_be_focused(timeout=10_000)
    # Escape is not an answer: the question still waits.
    assert _pending(base, question_id), "Escape should not answer the question"

    # The space opens at most one answer sheet a second; wait out that interval.
    page.wait_for_timeout(1_100)
    answer.click()
    expect(popover).to_be_visible(timeout=_UI_MS)
    form = popover.locator(_FORM)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)
    form.get_by_role("radio", name="Parquet").check()
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    verdict = _answered(question, question_sink)["hookSpecificOutput"]["decision"]
    assert verdict["behavior"] == "allow", verdict
    expect(popover).to_be_hidden(timeout=10_000)
    expect(page.locator("iframe[sandbox]").first).to_be_focused(timeout=10_000)
