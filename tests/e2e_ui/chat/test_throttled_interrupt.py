"""E2E: an Interrupt the server refuses keeps the turn stopping, and says so if it never lands.

A rate limiter answers the ``interrupt`` event (``POST /v1/sessions/{id}/events``)
with 429 before it reaches the session, so the agent keeps working. Until the
stop is accepted the chat must not claim the agent stopped: it keeps the turn
showing as "Stopping…", sends the stop again once the limit lifts, and settles
only when the agent really stops. A stop that fails outright (here a 500) says
the stop didn't reach the agent and gives back the running turn with Interrupt.

A real turn is held open on a mock-LLM gate. The test answers only the
browser's interrupt POSTs, standing in for the limiter; the server, runner and
agent are real.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm

_TOKEN = "sentinel-interrupt-6d1f"
_PROMPT = f"{_TOKEN} hold this turn open"
_REPLY = "sentinel-interrupt-reply-2c8e"
_TIMEOUT_MS = 30_000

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

_DESKTOP = pytest.mark.browser_context_args(
    viewport={"width": 1280, "height": 800}, record_video_size={"width": 1280, "height": 800}
)


def _soft(failures: list[str], label: str, check: Callable[[], None]) -> None:
    """Run one check and record its failure, so each symptom is reported on its own."""
    try:
        check()
    except AssertionError as exc:
        failures.append(f"{label}: {exc}")


def _server_status(base_url: str, session_id: str) -> str:
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return str(response.json().get("status") or "")


def _wait_until(page: Page, condition: Callable[[], object], timeout_s: float, what: str) -> None:
    """Poll ``condition``, letting the page's route handlers run (a bare sleep blocks them)."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: not within {timeout_s:g} s")
        page.wait_for_timeout(250)


def _expect_server_status(
    page: Page, base_url: str, session_id: str, wanted: str, timeout_s: float
) -> None:
    _wait_until(
        page,
        lambda: _server_status(base_url, session_id) == wanted,
        timeout_s,
        f"server reports {_server_status(base_url, session_id)!r}, not {wanted!r}",
    )


def _answer_interrupts(
    page: Page, session_id: str, answer: Callable[[Route], bool]
) -> tuple[list[str], list[str]]:
    """Let ``answer`` fulfil the browser's interrupt POSTs; the rest reach the server.

    :returns: Bodies of the interrupts answered here and of those passed through.
    """
    answered: list[str] = []
    passed: list[str] = []

    def _handle(route: Route) -> None:
        body = route.request.post_data or ""
        if route.request.method != "POST" or '"interrupt"' not in body:
            route.continue_()
            return
        if answer(route):
            answered.append(body)
            return
        passed.append(body)
        route.continue_()

    page.route(f"**/v1/sessions/{session_id}/events", _handle)
    return answered, passed


def _start_held_turn(page: Page, base_url: str, session_id: str, mock_url: str) -> Locator:
    """Send a prompt whose model reply is held on a gate; return the Interrupt button."""
    configure_mock_llm(
        mock_url, [{"text": _REPLY, "block": True}] * 4, key="throttled-interrupt", match=_TOKEN
    )
    page.add_init_script("localStorage.setItem('omnigent:background-session-titles', 'off')")
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
    composer.fill(_PROMPT)
    page.get_by_role("button", name="Send", exact=True).click()
    poll_until(lambda: httpx.get(f"{mock_url}/gate/pending", timeout=5.0).json()["pending"])
    interrupt = page.get_by_role("button", name="Interrupt", exact=True)
    expect(interrupt).to_be_visible(timeout=_TIMEOUT_MS)
    _expect_server_status(page, base_url, session_id, "running", 30.0)
    return interrupt


def _release_gates(mock_url: str) -> None:
    for _ in range(4):
        httpx.post(f"{mock_url}/gate/release", timeout=5.0)


@_DESKTOP
def test_throttled_interrupt_stays_stopping_until_the_stop_lands(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = seeded_session
    limited = {"on": True}

    def _refuse_while_limited(route: Route) -> bool:
        if not limited["on"]:
            return False
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **_SERVER_LIMIT["headers"]},
            body=json.dumps(_SERVER_LIMIT["body"]),
        )
        return True

    try:
        interrupt = _start_held_turn(page, base_url, session_id, mock_llm_server_url)
        refused, delivered = _answer_interrupts(page, session_id, _refuse_while_limited)
        working = page.get_by_test_id("working-indicator")
        failures: list[str] = []

        interrupt.click()
        _wait_until(page, lambda: refused, 10.0, "the browser sent the stop")
        _soft(
            failures,
            "the turn shows as stopping while the stop isn't accepted",
            lambda: expect(working).to_contain_text("Stopping", timeout=5_000),
        )
        page.wait_for_timeout(2_000)
        _soft(
            failures,
            "still stopping a moment later, while the limit holds",
            lambda: expect(working).to_contain_text("Stopping", timeout=1_000),
        )
        _soft(
            failures,
            "the agent is still working while the stop is refused",
            lambda: _expect_server_status(page, base_url, session_id, "running", 1.0),
        )

        limited["on"] = False
        _soft(
            failures,
            "the stop was sent again once the limit lifted",
            lambda: _wait_until(page, lambda: delivered, 30.0, "no stop passed through"),
        )
        _soft(
            failures,
            "the agent stopped",
            lambda: _expect_server_status(page, base_url, session_id, "idle", 30.0),
        )
        _soft(
            failures,
            "the chat settles once the agent stopped",
            lambda: expect(working).to_have_count(0, timeout=_TIMEOUT_MS),
        )
        assert not failures, "throttled interrupt:\n" + "\n".join(failures)
    finally:
        _release_gates(mock_llm_server_url)


@_DESKTOP
def test_failed_interrupt_says_so_and_gives_back_interrupt(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = seeded_session

    def _fail(route: Route) -> bool:
        route.fulfill(
            status=500,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"error": {"code": "internal_error", "message": "boom"}}),
        )
        return True

    try:
        interrupt = _start_held_turn(page, base_url, session_id, mock_llm_server_url)
        failed, _ = _answer_interrupts(page, session_id, _fail)
        working = page.get_by_test_id("working-indicator")
        notice = page.locator("[data-sonner-toast]").filter(
            has_text=re.compile(r"stop didn.t reach the agent", re.IGNORECASE)
        )
        failures: list[str] = []

        interrupt.click()
        _wait_until(page, lambda: failed, 10.0, "the browser sent the stop")
        _soft(
            failures,
            "a notice says the stop didn't reach the agent",
            lambda: expect(notice).to_be_visible(timeout=10_000),
        )
        _soft(
            failures,
            "the turn still shows as working",
            lambda: expect(working).to_be_visible(timeout=5_000),
        )
        _soft(
            failures,
            "Interrupt is offered again",
            lambda: expect(interrupt).to_be_enabled(timeout=5_000),
        )
        _soft(
            failures,
            "the agent is still working",
            lambda: _expect_server_status(page, base_url, session_id, "running", 1.0),
        )
        assert not failures, "failed interrupt:\n" + "\n".join(failures)

        # Control: with the fault gone, the same Interrupt stops the agent.
        page.unroute(f"**/v1/sessions/{session_id}/events")
        interrupt.click()
        _expect_server_status(page, base_url, session_id, "idle", 30.0)
    finally:
        _release_gates(mock_llm_server_url)
