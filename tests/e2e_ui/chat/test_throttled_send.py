"""E2E: a message send the server throttles (HTTP 429) reads as rate limiting.

A rate limiter answers ``POST /v1/sessions/{id}/events`` with 429 before the
message reaches the session, so nothing was sent and nothing failed: once the
limit lifts, sending the same text again works. The chat should say that the
message was rate limited and not sent, give the ``Retry-After`` wait when the
limiter sent one (and promise no wait when it didn't), keep the text in the
composer, and leave the session's sidebar row without an error badge.

Two limiter shapes are covered: the server's own (``Retry-After`` plus a
``rate_limited`` envelope) and an upstream gateway's (no ``Retry-After``, its
own JSON body). The test answers the send itself, standing in for the limiter;
everything else is the real server, runner and agent. After the limit lifts,
the same text is resent from the composer and the agent's reply arrives.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import configure_mock_llm

_COMPOSER = 'textarea[aria-label="Message the agent"]'
_USER_BUBBLE = '[data-testid="message-bubble"][data-role="user"]'
_ASSISTANT_BUBBLE = '[data-testid="message-bubble"][data-role="assistant"]'

_PROMPT = "throttled-send-sentinel summarize the open incidents"
_REPLY = "throttled-send-reply-after-the-limit-lifted"

_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class _Limiter:
    """How a rate limiter answers the throttled send."""

    headers: dict[str, str]
    body: dict[str, object]
    # The wait the chat should name, e.g. "10s"; None when it must name none.
    wait: str | None


_SERVER_LIMIT = _Limiter(
    headers={"Retry-After": "10"},
    body={
        "error": {
            "code": "rate_limited",
            "message": "Too many requests for session_events; retry in 10 s.",
            "limit": {"name": "session_events", "scope": "user", "retry_after_s": 10},
        }
    },
    wait="10s",
)

_GATEWAY_LIMIT = _Limiter(
    headers={},
    body={
        "error_code": "REQUEST_LIMIT_EXCEEDED",
        "message": "Too many requests. Please wait a moment and try again.",
    },
    wait=None,
)


def _row(page: Page, session_id: str) -> Locator:
    """Locate the session's sidebar row by its link."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def _error_badge(row: Locator) -> Locator:
    """Locate the row's red "Latest message is an error" badge."""
    return row.locator('[data-testid="session-state-badge"][data-state="error"]')


def _throttle_send(page: Page, session_id: str, limiter: _Limiter) -> list[str]:
    """Answer every message POST carrying ``_PROMPT`` with 429 while routed.

    :returns: Bodies of the throttled POSTs, so the test can prove the 429 was served.
    """
    throttled: list[str] = []

    def _handle(route: Route) -> None:
        body = route.request.post_data or ""
        if route.request.method != "POST" or _PROMPT not in body:
            route.continue_()
            return
        throttled.append(body)
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **limiter.headers},
            body=json.dumps(limiter.body),
        )

    page.route(f"**/v1/sessions/{session_id}/events", _handle)
    return throttled


def _assert_not_truncated(element: Locator) -> None:
    """Fail when a single-line element's text overflows into an ellipsis."""
    overflow = element.evaluate(
        "e => ({text: e.textContent, over: e.scrollWidth > e.clientWidth})"
    )
    assert not overflow["over"], f"truncated: {overflow['text']!r}"


def _soft(failures: list[str], label: str, check: Callable[[], None]) -> None:
    """Run one check and record its failure, so each symptom is reported on its own."""
    try:
        check()
    except AssertionError as exc:
        failures.append(f"{label}: {exc}")


# A desktop window; the chat opens with its files panel beside it, narrowing the column.
@pytest.mark.browser_context_args(
    viewport={"width": 1280, "height": 800}, record_video_size={"width": 1280, "height": 800}
)
@pytest.mark.parametrize("limiter", [_SERVER_LIMIT, _GATEWAY_LIMIT], ids=["server", "gateway"])
def test_throttled_send_says_rate_limited_and_keeps_session_healthy(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
    limiter: _Limiter,
) -> None:
    """A 429 on send explains itself, keeps the text, and doesn't flag the session."""
    base_url, session_id = seeded_session
    configure_mock_llm(mock_llm_server_url, [{"text": _REPLY}], match=_PROMPT)

    page.goto(f"{base_url}/c/{session_id}")
    composer = page.locator(_COMPOSER)
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
    row = _row(page, session_id)
    expect(row).to_be_visible(timeout=_TIMEOUT_MS)

    throttled = _throttle_send(page, session_id, limiter)
    composer.fill(_PROMPT)
    page.get_by_role("button", name="Send", exact=True).click()

    # The send reached the limiter and the chat answered it with a card.
    card = page.get_by_test_id("error-pill").last
    expect(card).to_be_visible(timeout=_TIMEOUT_MS)
    assert len(throttled) == 1, f"expected one throttled send POST, saw {len(throttled)}"

    failures: list[str] = []
    headline = card.get_by_test_id("error-headline")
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
    if limiter.wait is not None:
        wait = limiter.wait
        _soft(
            failures,
            "card gives the Retry-After wait",
            lambda: expect(headline).to_contain_text(wait),
        )
    else:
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
        "composer keeps the unsent text",
        lambda: expect(composer).to_have_value(_PROMPT, timeout=10_000),
    )
    _soft(
        failures,
        "sidebar row has no error badge",
        lambda: expect(_error_badge(row)).to_have_count(0),
    )
    assert not failures, "throttled send:\n" + "\n".join(failures)

    # The limit lifts: the same text goes out from the composer and the agent answers.
    page.unroute(f"**/v1/sessions/{session_id}/events")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_USER_BUBBLE).filter(has_text=_PROMPT)).to_be_visible(timeout=_TIMEOUT_MS)
    expect(page.locator(_ASSISTANT_BUBBLE).filter(has_text=_REPLY)).to_be_visible(
        timeout=_TIMEOUT_MS
    )
    expect(composer).to_have_value("")
    expect(_error_badge(row)).to_have_count(0)
