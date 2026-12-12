"""E2E: a message send the server throttles (HTTP 429) waits and resends on its own.

A rate limiter answers ``POST /v1/sessions/{id}/events`` with 429 before the
message reaches the session, so nothing was sent and a resend can't duplicate
it. The chat should keep the message in the transcript as a pending message, with
"Rate limited, retrying in …" under it, not move it to the composer's queue; send
it again on its own; and get the agent's reply with no click, leaving no error
card or sidebar error badge. Under the platform's ``Retry-After: 1``, the resends
reach through the minute's budget rather than stopping after a few tries, with a
last one at its edge, so a limit that lifts even late in the minute still delivers
the message with no click. When the limit outlasts the budget, the chat gives up
calmly: a "Rate limited: not sent" notice that promises no wait when the limiter
named none, the message kept in the transcript with a Retry, and still no error
badge.

The test answers the send itself, standing in for the limiter: the server's
own shape (``Retry-After`` plus a ``rate_limited`` envelope) for the resend, the
platform proxy's (``Retry-After: 1`` and an ``error_code`` body) for the sustained
limit, and an upstream gateway's (no ``Retry-After``) for the give-up. Everything else is
the real server, runner and agent.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import configure_mock_llm
from tests.e2e_ui.sessions._sidebar_helpers import sidebar_row

_COMPOSER = 'textarea[aria-label="Message the agent"]'
_USER_BUBBLE = '[data-testid="message-bubble"][data-role="user"]'
_ASSISTANT_BUBBLE = '[data-testid="message-bubble"][data-role="assistant"]'

_TIMEOUT_MS = 30_000
# The client's last resend comes at the 60 s budget's edge (59 s after the first refusal);
# the margin covers that request and the card's render.
_GIVE_UP_MS = 80_000
# Sustained limits that outlast four jittered resends (at most 1.5 + 3 + 6 + 12 s, plus the
# waits the page's own window adds): one lifts mid-budget, the other near its end, where
# usually only the last resend, at the budget's edge, comes after it.
_SUSTAINED_LIMITS_S = pytest.mark.parametrize("limit_s", [27.0, 48.0], ids=["27s", "48s"])
# The last resend comes at 59 s; the margin covers the agent's reply.
_RECOVERY_MS = 90_000

_SERVER_LIMIT = {
    "headers": {"Retry-After": "1"},
    "body": {
        "error": {
            "code": "rate_limited",
            "message": "Too many requests for session_events; retry in 1 s.",
            "limit": {"name": "session_events", "scope": "user", "retry_after_s": 1},
        }
    },
}

_PLATFORM_LIMIT = {
    "headers": {"Retry-After": "1"},
    "body": {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."},
}

_GATEWAY_LIMIT = {
    "headers": {},
    "body": {
        "error_code": "REQUEST_LIMIT_EXCEEDED",
        "message": "Too many requests. Please wait a moment and try again.",
    },
}

# A desktop window; the chat opens with its files panel beside it, narrowing the column.
_DESKTOP = pytest.mark.browser_context_args(
    viewport={"width": 1280, "height": 800}, record_video_size={"width": 1280, "height": 800}
)


def _error_badge(row: Locator) -> Locator:
    """Locate the row's red "Latest message is an error" badge."""
    return row.locator('[data-testid="session-state-badge"][data-state="error"]')


def _throttle_sends(
    page: Page, session_id: str, prompt: str, limit: dict[str, dict], refusals: int | None
) -> tuple[list[str], list[str]]:
    """Answer the first ``refusals`` message POSTs carrying ``prompt`` with 429 (all if None).

    :returns: Bodies of the throttled POSTs and of those passed through to the server.
    """
    throttled: list[str] = []
    delivered: list[str] = []

    def _handle(route: Route) -> None:
        body = route.request.post_data or ""
        if route.request.method != "POST" or prompt not in body:
            route.continue_()
            return
        if refusals is not None and len(throttled) >= refusals:
            delivered.append(body)
            route.continue_()
            return
        throttled.append(body)
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **limit["headers"]},
            body=json.dumps(limit["body"]),
        )

    page.route(f"**/v1/sessions/{session_id}/events", _handle)
    return throttled, delivered


def _throttle_sends_for(
    page: Page, session_id: str, prompt: str, limit: dict[str, dict], seconds: float
) -> tuple[list[float], list[str]]:
    """Answer message POSTs carrying ``prompt`` with 429 until ``seconds`` after the first.

    :returns: When each throttled POST came (seconds after the first), and the bodies
        passed through to the server once the limit lifted.
    """
    throttled: list[float] = []
    delivered: list[str] = []
    started: list[float] = []

    def _handle(route: Route) -> None:
        body = route.request.post_data or ""
        if route.request.method != "POST" or prompt not in body:
            route.continue_()
            return
        now = time.monotonic()
        if not started:
            started.append(now)
        if now - started[0] >= seconds:
            delivered.append(body)
            route.continue_()
            return
        throttled.append(round(now - started[0], 1))
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **limit["headers"]},
            body=json.dumps(limit["body"]),
        )

    page.route(f"**/v1/sessions/{session_id}/events", _handle)
    return throttled, delivered


def _user_messages_on_server(base_url: str, session_id: str, prompt: str) -> int:
    """Count the session's persisted user messages carrying ``prompt``."""
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items", params={"limit": 1000}, timeout=10.0
    )
    response.raise_for_status()
    return sum(
        1
        for item in response.json()["data"]
        if item.get("role") == "user" and prompt in json.dumps(item.get("content"))
    )


def _assert_not_truncated(element: Locator) -> None:
    """Fail when a single-line element's text overflows into an ellipsis."""
    overflows = element.evaluate("e => e.scrollWidth > e.clientWidth")
    assert not overflows, f"truncated: {element.text_content()!r}"


def _rate_limit_note(page: Page, prompt: str) -> Locator:
    """The rate-limit note under the user's bubble carrying ``prompt``."""
    bubble = page.locator(_USER_BUBBLE).filter(has_text=prompt)
    return bubble.get_by_test_id("message-rate-limited")


def _retry_button(page: Page, prompt: str) -> Locator:
    """Retry on the user's bubble carrying ``prompt``."""
    return (
        page.locator(_USER_BUBBLE)
        .filter(has_text=prompt)
        .get_by_role("button", name="Retry sending this message")
    )


def _soft(failures: list[str], label: str, check: Callable[[], None]) -> None:
    """Run one check and record its failure, so each symptom is reported on its own."""
    try:
        check()
    except AssertionError as exc:
        failures.append(f"{label}: {exc}")


def _open_chat(page: Page, base_url: str, session_id: str) -> tuple[Locator, Locator]:
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.locator(_COMPOSER)
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
    row = sidebar_row(page, session_id)
    expect(row).to_be_visible(timeout=_TIMEOUT_MS)
    return composer, row


@_DESKTOP
def test_throttled_send_waits_and_resends_on_its_own(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """Two 429s, then the limit lifts: the message goes out once, with no click."""
    base_url, session_id = seeded_session
    prompt = "throttled-resend-sentinel summarize the open incidents"
    reply = "throttled-resend-reply-without-a-click"
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=prompt)
    composer, row = _open_chat(page, base_url, session_id)

    throttled, delivered = _throttle_sends(page, session_id, prompt, _SERVER_LIMIT, refusals=2)
    composer.fill(prompt)
    page.get_by_role("button", name="Send", exact=True).click()

    failures: list[str] = []
    _soft(
        failures,
        "the message waits in the transcript, rate limited, to go again",
        lambda: expect(_rate_limit_note(page, prompt)).to_contain_text(
            "Rate limited", timeout=10_000
        ),
    )
    _soft(
        failures,
        "the message isn't moved to the composer's queue",
        lambda: expect(page.get_by_test_id("composer-queued-strip")).to_have_count(0),
    )
    _soft(
        failures,
        "the agent's reply arrives with no click",
        lambda: expect(page.locator(_ASSISTANT_BUBBLE).filter(has_text=reply)).to_be_visible(
            timeout=_TIMEOUT_MS
        ),
    )
    if len(throttled) != 2:
        failures.append(f"the limiter refused two sends: saw {len(throttled)}")
    if len(delivered) != 1:
        failures.append(f"exactly one send reached the server: saw {len(delivered)}")
    on_server = _user_messages_on_server(base_url, session_id, prompt)
    if on_server != 1:
        failures.append(f"the server holds exactly one copy of the message: saw {on_server}")
    _soft(
        failures,
        "exactly one copy of the message shows",
        lambda: expect(page.locator(_USER_BUBBLE).filter(has_text=prompt)).to_have_count(1),
    )
    _soft(
        failures,
        "no error card",
        lambda: expect(page.get_by_test_id("error-pill")).to_have_count(0),
    )
    _soft(failures, "the composer is empty", lambda: expect(composer).to_have_value(""))
    _soft(
        failures,
        "sidebar row has no error badge",
        lambda: expect(_error_badge(row)).to_have_count(0),
    )
    assert not failures, "throttled send:\n" + "\n".join(failures)


@_DESKTOP
@_SUSTAINED_LIMITS_S
def test_throttled_send_lands_after_a_sustained_platform_limit(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
    limit_s: float,
) -> None:
    """The platform's ``Retry-After: 1`` for 27 or 48 s: the message still goes out, no click.

    Four resends under a 1 s hint span about 15-24 s, so limits like these used to
    outlast them; the resends now reach through the 60 s budget instead.
    """
    base_url, session_id = seeded_session
    prompt = "sustained-limit-sentinel summarize the open incidents"
    reply = "sustained-limit-reply-without-a-click"
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=prompt)
    composer, row = _open_chat(page, base_url, session_id)

    throttled, delivered = _throttle_sends_for(page, session_id, prompt, _PLATFORM_LIMIT, limit_s)
    composer.fill(prompt)
    page.get_by_role("button", name="Send", exact=True).click()

    failures: list[str] = []
    _soft(
        failures,
        "the agent's reply arrives after the limit lifts, with no click",
        lambda: expect(page.locator(_ASSISTANT_BUBBLE).filter(has_text=reply)).to_be_visible(
            timeout=_RECOVERY_MS
        ),
    )
    print(
        f"sustained-limit send ({limit_s:.0f} s): throttled at {throttled} s;"
        f" delivered {len(delivered)}"
    )
    if len(delivered) != 1:
        failures.append(
            f"exactly one send reached the server after the lift: saw {len(delivered)}"
            f" (throttled at {throttled} s)"
        )
    if len(throttled) > 8:
        failures.append(f"the resends stayed paced: {len(throttled)} sends at {throttled} s")
    on_server = _user_messages_on_server(base_url, session_id, prompt)
    if on_server != 1:
        failures.append(f"the server holds exactly one copy of the message: saw {on_server}")
    _soft(
        failures,
        "exactly one copy of the message shows",
        lambda: expect(page.locator(_USER_BUBBLE).filter(has_text=prompt)).to_have_count(1),
    )
    _soft(
        failures,
        "no rate-limit card is left behind",
        lambda: expect(page.get_by_test_id("error-pill")).to_have_count(0),
    )
    _soft(
        failures,
        "sidebar row has no error badge",
        lambda: expect(_error_badge(row)).to_have_count(0),
    )
    assert not failures, "sustained-limit send:\n" + "\n".join(failures)


@_DESKTOP
def test_throttled_send_gives_up_calmly_when_the_limit_outlasts_its_resends(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """Every send refused: a few resends, then a calm notice and the message kept for Retry."""
    base_url, session_id = seeded_session
    prompt = "throttled-give-up-sentinel summarize the open incidents"
    reply = "throttled-give-up-reply-after-the-limit-lifted"
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=prompt)
    composer, row = _open_chat(page, base_url, session_id)

    throttled, _delivered = _throttle_sends(page, session_id, prompt, _GATEWAY_LIMIT, None)
    composer.fill(prompt)
    page.get_by_role("button", name="Send", exact=True).click()

    card = page.get_by_test_id("error-pill").last
    expect(card).to_be_visible(timeout=_GIVE_UP_MS)
    headline = card.get_by_test_id("error-headline")

    failures: list[str] = []
    if not 2 <= len(throttled) <= 9:
        failures.append(f"it resent on its own, a bounded number of times: {len(throttled)} sends")
    _soft(
        failures,
        "card names rate limiting",
        lambda: expect(headline).to_have_text(
            re.compile(r"rate limit|too many requests", re.IGNORECASE)
        ),
    )
    _soft(
        failures,
        "card says the message wasn't sent",
        lambda: expect(headline).to_have_text(re.compile(r"not sent|wasn.t sent", re.IGNORECASE)),
    )
    _soft(
        failures,
        "card promises no wait without Retry-After",
        lambda: expect(headline).not_to_have_text(
            re.compile(r"\d+\s*(?:s\b|sec|second|minute)", re.IGNORECASE)
        ),
    )
    _soft(failures, "card headline shows in full", lambda: _assert_not_truncated(headline))
    _soft(
        failures,
        "no generic failure headline",
        lambda: expect(page.get_by_text("Something went wrong")).to_have_count(0),
    )
    _soft(
        failures,
        "the message stays in the transcript, marked not sent",
        lambda: expect(_rate_limit_note(page, prompt)).to_contain_text(
            "Rate limited: not sent", timeout=10_000
        ),
    )
    _soft(
        failures,
        "the message offers Retry",
        lambda: expect(_retry_button(page, prompt)).to_be_visible(),
    )
    _soft(
        failures,
        "the message isn't in the composer's queue",
        lambda: expect(page.get_by_test_id("composer-queued-strip")).to_have_count(0),
    )
    _soft(
        failures,
        "sidebar row has no error badge",
        lambda: expect(_error_badge(row)).to_have_count(0),
    )
    assert not failures, "throttled send:\n" + "\n".join(failures)

    # The limit lifts: the user's Retry sends the kept message and the agent answers.
    page.unroute(f"**/v1/sessions/{session_id}/events")
    _retry_button(page, prompt).click()
    expect(page.locator(_USER_BUBBLE).filter(has_text=prompt)).to_be_visible(timeout=_TIMEOUT_MS)
    expect(page.locator(_ASSISTANT_BUBBLE).filter(has_text=reply)).to_be_visible(
        timeout=_TIMEOUT_MS
    )
    expect(composer).to_have_value("")
    expect(_error_badge(row)).to_have_count(0)
