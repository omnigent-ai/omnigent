"""Browser e2e for copying a session id from the header info popover.

The top-right agent-info popover is the session metadata surface: it carries
session cost, token usage, and session policies. The durable ``conv_...`` id
belongs there too so users can recover a killed native terminal with a CLI
resume command.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from playwright.sync_api import Page, Route, expect


# The header only mounts once the session binds and hydrates, so the
# info trigger can lag behind ``goto`` — clicking it while the header is
# still settling occasionally times out (or opens a popover that re-renders
# out from under the copy button). Rerun on failure rather than paper over
# the race with longer per-action waits.
@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_agent_info_copies_session_id(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """The header info popover copies the durable session id.

    Failure modes this catches:

    - The session id is only exposed in sidebar row actions, not in the
      top-right info block requested by reviewers.
    - The copy handler writes a title / URL instead of the exact ``conv_...``.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    title = f"e2e-info-copy-id-{uuid.uuid4().hex[:8]}"
    resp = httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"title": title},
        timeout=10.0,
    )
    resp.raise_for_status()

    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
    page.goto(f"{base_url}/c/{session_id}")

    # Wait for the header info trigger to mount + become actionable before
    # clicking: the button only renders once the session binds, and clicking
    # mid-hydration is the main flake source here.
    trigger = page.get_by_test_id("agent-info-trigger")
    expect(trigger).to_be_visible(timeout=30_000)
    trigger.click()

    expect(page.get_by_test_id("agent-info-session-id")).to_have_text(session_id)
    copy_button = page.get_by_test_id("agent-info-copy-session-id")
    expect(copy_button).to_be_visible()
    copy_button.click(force=True)
    expect(page.get_by_role("button", name="Copied session ID")).to_be_visible()

    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == session_id


def test_agent_info_opens_once_the_conversation_has_loaded(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """The info popover stays shut while the conversation loads, then opens as usual.

    Failure mode this catches: the popover opens over "Loading conversation…" and
    shows the session before the chat has it. Holding the transcript keeps the
    page in that state for as long as the test needs.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    transcript_url = f"**/v1/sessions/{session_id}/items*"
    held_transcript: list[Route] = []

    def hold(route: Route) -> None:
        held_transcript.append(route)

    page.route(transcript_url, hold)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_text("Loading conversation…")).to_be_visible()
    trigger = page.get_by_test_id("agent-info-trigger")
    panel = page.get_by_test_id("agent-info-panel")

    # The tooltip shows only while the popover is shut, once the hover has registered.
    trigger.hover()
    expect(page.get_by_role("tooltip")).to_have_text("Agent tools & policies")
    expect(panel).to_have_count(0)
    # The trigger reports itself unavailable, so a plain click would wait for it.
    trigger.click(force=True)
    expect(trigger).to_have_attribute("aria-expanded", "false")
    expect(panel).to_have_count(0)
    assert held_transcript, "the transcript request was not held"

    for route in held_transcript:
        route.continue_()
    page.unroute(transcript_url)
    expect(page.get_by_role("textbox", name="Message the agent")).to_be_visible()
    page.mouse.move(0, 0)
    trigger.hover()
    expect(panel).to_be_visible()
    expect(page.get_by_test_id("agent-info-session-id")).to_have_text(session_id)
