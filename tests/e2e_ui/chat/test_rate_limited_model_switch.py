"""E2E: a model switch the rate limiter refuses (HTTP 429) lands on its own once it lifts.

The user types ``/model <name>`` in the composer. Model, effort and permission-mode
switches all send ``PATCH /v1/sessions/{id}``; a rate limiter answers that PATCH
with 429 before the server sees it, so nothing changed and sending it again can't
apply it twice. The page should wait out the limit and send the switch again by
itself, so the session ends on the new model with no second command, the PATCH
reaches the server once, and no raw "Too many requests" text is left under the
composer.

The test answers the PATCH itself, standing in for the limiter, in two shapes:
the platform proxy's (``Retry-After: 1`` and an ``error_code`` body) and the
server's own (``Retry-After: 10`` and a ``rate_limited`` envelope). Everything
else is the real server, runner and agent.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

_COMPOSER = 'textarea[aria-label="Message the agent"]'
# The line under the composer where a command's failure is reported.
_COMPOSER_FEEDBACK = "[data-escape-owner]"
# How long the limiter refuses the switch, from its first refusal.
_LIMIT_S = 20.0
# Past the 60 s retry budget, plus the last request.
_LANDS_WITHIN_S = 75.0

_LIMITS = {
    "platform": (
        {"Retry-After": "1"},
        {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."},
    ),
    "server": (
        {"Retry-After": "10"},
        {
            "error": {
                "code": "rate_limited",
                "message": "Too many requests for session_update; retry in 10 s.",
                "limit": {"name": "session_update", "scope": "user", "retry_after_s": 10},
            }
        },
    ),
}

# A desktop window; the chat opens with its files panel beside it, narrowing the column.
_DESKTOP = pytest.mark.browser_context_args(
    viewport={"width": 1280, "height": 800}, record_video_size={"width": 1280, "height": 800}
)


def _model_override(base_url: str, session_id: str) -> object:
    """The session's model override as the server holds it."""
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return response.json().get("model_override")


def _throttle_switches(
    page: Page, session_id: str, headers: dict[str, str], body: dict
) -> tuple[list[float], list[float]]:
    """Refuse the session's PATCHes with 429 until ``_LIMIT_S`` after the first.

    :returns: When each refused PATCH came and when each one let through came,
        in seconds after the first.
    """
    refused: list[float] = []
    passed: list[float] = []
    started: list[float] = []

    def limit(route: Route) -> None:
        if route.request.method != "PATCH":
            route.continue_()
            return
        now = time.monotonic()
        if not started:
            started.append(now)
        if now - started[0] >= _LIMIT_S:
            passed.append(round(now - started[0], 1))
            route.continue_()
            return
        refused.append(round(now - started[0], 1))
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **headers},
            body=json.dumps(body),
        )

    page.route(re.compile(rf"/v1/sessions/{session_id}$"), limit)
    return refused, passed


def _soft(failures: list[str], label: str, check: Callable[[], None]) -> None:
    """Run one check and record its failure, so each symptom is reported on its own."""
    try:
        check()
    except AssertionError as exc:
        failures.append(f"{label}: {exc}")


@_DESKTOP
@pytest.mark.parametrize("shape", list(_LIMITS))
def test_rate_limited_model_switch_lands_on_its_own(
    page: Page, seeded_session: tuple[str, str], shape: str
) -> None:
    """The switch's PATCH refused for 20 s: the new model lands after the lift, no retyping."""
    base_url, session_id = seeded_session
    headers, body = _LIMITS[shape]
    target = f"rate-limited-switch-{shape}"

    page.goto(f"{base_url}/c/{session_id}")
    composer = page.locator(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    refused, passed = _throttle_switches(page, session_id, headers, body)
    composer.fill(f"/model {target}")
    composer.press("Enter")

    failures: list[str] = []
    # Wait in the page, not with a plain sleep: the sync API only answers the limiter's
    # routes while the test is inside a Playwright call.
    deadline = time.monotonic() + _LANDS_WITHIN_S
    while time.monotonic() < deadline and _model_override(base_url, session_id) != target:
        page.wait_for_timeout(500)
    if _model_override(base_url, session_id) != target:
        failures.append(
            f"the switch landed after the lift with no retyping: the server holds"
            f" {_model_override(base_url, session_id)!r} (refused at {refused} s,"
            f" let through at {passed} s)"
        )
    print(f"{shape}: refused at {refused} s; let through at {passed} s")
    if len(passed) > 1:
        failures.append(f"the switch reached the server once: {len(passed)} PATCHes at {passed} s")
    if len(refused) > 8:
        failures.append(f"the retries stayed paced: {len(refused)} refusals at {refused} s")
    _soft(
        failures,
        "no raw rate-limit text is left under the composer",
        lambda: expect(
            page.locator(_COMPOSER_FEEDBACK).filter(
                has_text=re.compile(r"Too many requests", re.IGNORECASE)
            )
        ).to_have_count(0, timeout=10_000),
    )
    assert not failures, f"rate-limited model switch ({shape}):\n" + "\n".join(failures)
