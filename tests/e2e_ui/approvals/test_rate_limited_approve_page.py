"""The standalone approval page waits out a rate limit instead of giving up.

The REPL prints ``/approve/<session>/<elicitation>`` when a policy returns ASK in
URL mode. Under a short rate limit, the page has to keep going on its own: it
loads the request once the limit lets it, and an Approve the limit refused still
reaches the agent, so the agent isn't left waiting on a decision the user made.

Each case parks a real gated-push ASK (the ``approval_session`` agent and its
mock LLM), then refuses one of the page's two requests with
``429, Retry-After: 1`` for a few seconds from its first refusal and lets it
through after that. Everything else is the real server and runner.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

_COMPOSER = "Send a message…"
_APPROVAL_CARD = '[data-testid="approval-card"]'
# How long the limiter refuses the request, from its first refusal.
_LIMIT_S = 10.0
# The 60 s retry budget, plus the last request.
_LANDS_WITHIN_S = 75.0
_REFUSAL = {
    "status": 429,
    "headers": {"Content-Type": "application/json", "Retry-After": "1"},
    "body": json.dumps({"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."}),
}


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    """The session snapshot's pending elicitations, as the server holds them."""
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def _park_elicitation(page: Page, base_url: str, session_id: str) -> str:
    """Drive the agent to a parked gated-push ASK and return its elicitation id."""
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Run the command now.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first).to_be_visible(
        timeout=120_000
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        pending = _pending_elicitations(base_url, session_id)
        if pending:
            return pending[0]["elicitation_id"]
        # The page's own timer, so its routes keep being served while we wait.
        page.wait_for_timeout(250)
    raise AssertionError("the server never parked the approval prompt")


class _Limiter:
    """Refuse one request of the page's for ``_LIMIT_S`` from its first refusal."""

    def __init__(self, method: str, path_suffix: str) -> None:
        self.method = method
        self.path_suffix = path_suffix
        self.first: float | None = None
        self.refused: list[float] = []
        self.let_through: list[float] = []

    def __call__(self, route: Route) -> None:
        request = route.request
        if request.method != self.method or not request.url.split("?")[0].endswith(
            self.path_suffix
        ):
            route.continue_()
            return
        now = time.monotonic()
        if self.first is None:
            self.first = now
        if now - self.first < _LIMIT_S:
            self.refused.append(round(now - self.first, 1))
            route.fulfill(**_REFUSAL)
            return
        self.let_through.append(round(now - self.first, 1))
        route.continue_()

    def summary(self) -> str:
        return f"refused at {self.refused} s; let through at {self.let_through} s"


def _wait_until(page: Page, predicate, timeout_s: float) -> bool:
    """Wait in the page until *predicate* holds; return whether it did."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(250)
    return bool(predicate())


@pytest.mark.timeout(600)
def test_approve_page_loads_once_a_rate_limit_lifts(
    page: Page, approval_session: tuple[str, str]
) -> None:
    """A refused load comes back by itself, and the request can then be approved."""
    base_url, session_id = approval_session
    elicitation_id = _park_elicitation(page, base_url, session_id)
    limiter = _Limiter("GET", f"/elicitations/{elicitation_id}")
    page.route("**/v1/sessions/*/elicitations/*", limiter)

    page.goto(f"{base_url}/approve/{session_id}/{elicitation_id}")
    approve = page.get_by_role("button", name="Approve")
    loaded = _wait_until(page, lambda: approve.count() > 0, _LANDS_WITHIN_S)
    print(f"\nload: {limiter.summary()}")

    assert limiter.refused, "the limiter never refused the page's load"
    assert loaded, (
        f"the page never loaded the request after the limit lifted ({limiter.summary()})"
    )
    assert len(limiter.refused) <= 8, f"the page retried without backing off ({limiter.summary()})"
    expect(page.get_by_text("429")).to_have_count(0)

    # The page that recovered resolves the same parked prompt.
    approve.click()
    expect(page.get_by_text("You can close this page.")).to_be_visible(timeout=30_000)
    assert _wait_until(page, lambda: not _pending_elicitations(base_url, session_id), 30), (
        "the approval never reached the server"
    )


@pytest.mark.timeout(600)
def test_approve_page_approval_lands_once_a_rate_limit_lifts(
    page: Page, approval_session: tuple[str, str]
) -> None:
    """An Approve the limit refused reaches the agent by itself, once."""
    base_url, session_id = approval_session
    elicitation_id = _park_elicitation(page, base_url, session_id)
    limiter = _Limiter("POST", f"/elicitations/{elicitation_id}/resolve")
    page.route("**/v1/sessions/*/elicitations/*/resolve", limiter)

    page.goto(f"{base_url}/approve/{session_id}/{elicitation_id}")
    expect(page.get_by_text("Approval required")).to_be_visible(timeout=30_000)
    page.get_by_role("button", name="Approve").click()
    # While the limit refuses it, the verdict hasn't reached the agent, so the page
    # mustn't say it's safe to close: closing it would drop the retry.
    assert _wait_until(page, lambda: bool(limiter.refused), 10), (
        "the limiter never refused the approval"
    )
    expect(page.get_by_text("You can close this page.")).to_have_count(0)

    drained = _wait_until(
        page, lambda: not _pending_elicitations(base_url, session_id), _LANDS_WITHIN_S
    )
    print(f"\nresolve: {limiter.summary()}")

    assert drained, (
        f"the approval never reached the server after the limit lifted ({limiter.summary()})"
    )
    assert len(limiter.let_through) == 1, (
        f"the approval was sent more than once ({limiter.summary()})"
    )
    assert len(limiter.refused) <= 8, f"the page retried without backing off ({limiter.summary()})"
    expect(page.get_by_text("You can close this page.")).to_be_visible(timeout=30_000)
    expect(page.get_by_text("429")).to_have_count(0)
