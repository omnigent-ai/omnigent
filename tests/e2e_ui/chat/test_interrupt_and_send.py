"""Interrupt and send stops a claude-sdk turn (real ``claude`` CLI, mock model) at once.

The held reply takes minutes, so only a stopped turn explains the quick answers below."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until
from tests.e2e_ui._claude_sdk_session import create_claude_sdk_session
from tests.e2e_ui.conftest import _ensure_runner_online, _server_state, configure_mock_llm

_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_USER = '[data-testid="message-bubble"][data-role="user"]'
# Far longer than the answers below may take, so only a stopped turn explains them.
_HELD_REPLY = {"text": "The long report, finally finished.", "delay": 300}
_ANSWER_TIMEOUT_MS = 90_000
_WATCH = """(() => {
  const log = (window.__log = []);
  const begun = performance.now();
  const add = (...entry) => log.push([Math.round(performance.now() - begun), ...entry]);
  const plain = window.fetch;
  window.fetch = async (...args) => {
    const url = String(args[0]?.url ?? args[0]);
    const response = await plain(...args);
    if (!/sessions\\/[^/]+\\/(stream|items|events)/.test(url)) return response;
    add("OPEN", args[1]?.method ?? "GET", url.replace(/.*sessions/, ""), response.status);
    if (!response.body) return response;
    const [app, mine] = response.body.tee();
    (async () => {
      const reader = mine.getReader();
      const decoder = new TextDecoder();
      for (;;) {
        const { done, value } = await reader.read().catch(() => ({ done: true }));
        if (done) return add("END", url.replace(/.*sessions/, ""));
        add(url.includes("/stream") ? "SSE" : "BODY", decoder.decode(value, { stream: true }));
      }
    })();
    return new Response(app, response);
  };
  let last = "";
  const sample = () => {
    const now = JSON.stringify(
      [...document.querySelectorAll('[data-testid="message-bubble"]')].map((bubble) => [
        bubble.dataset.role, bubble.dataset.responseStableId ?? "", bubble.textContent,
      ]),
    );
    if (now !== last) add("SHOWN", (last = now));
    requestAnimationFrame(sample);
  };
  sample();
})()"""


def _pause_ms(request: pytest.FixtureRequest) -> int:
    """Hold each step long enough to read it, only when the journey is filmed."""
    filmed = os.environ.get("OMNIGENT_E2E_RECORD_DIR") or request.config.getoption("video", "off")
    return 1_500 if filmed not in (None, "", "off") else 0


def _start_session(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    replies: dict[str, str],
) -> tuple[str, str]:
    if shutil.which("claude") is None:
        pytest.skip("the claude CLI is required for the claude-sdk harness")
    respawned_runner = _ensure_runner_online(live_server, tmp_path_factory)
    request.addfinalizer(lambda: terminate_process(respawned_runner))
    uid = uuid.uuid4().hex[:6]
    configure_mock_llm(mock_llm_server_url, [_HELD_REPLY] * 3, match=f"{uid}long")
    # Spare entries absorb the claude CLI's side calls that also carry the user text. A
    # resumed turn's request carries earlier tokens too; equal-length tokens let the newest win.
    for token, text in replies.items():
        configure_mock_llm(mock_llm_server_url, [{"text": text}] * 3, match=f"{uid}{token}")
    session_id, _name = create_claude_sdk_session(
        live_server,
        str(_server_state["runner_id"]),
        mock_llm_server_url,
        name_prefix="interrupt-and-send",
    )

    def delete_session() -> None:
        with contextlib.suppress(httpx.HTTPError):  # best-effort cleanup
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=30.0)

    request.addfinalizer(delete_session)
    return session_id, uid


def _start_long_turn(page: Page, mock_llm_server_url: str, uid: str, pause_ms: int) -> None:
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_editable(timeout=60_000)
    composer.fill(f"Write a long report on the whole codebase. {uid}long")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.get_by_role("button", name="Interrupt", exact=True)).to_be_visible(timeout=60_000)

    def model_is_working() -> bool:
        response = httpx.get(f"{mock_llm_server_url}/mock/requests", timeout=10.0)
        response.raise_for_status()
        return any(f"{uid}long" in str(body) for body in response.json()["requests"])

    poll_until(model_is_working, timeout_s=60)
    page.wait_for_timeout(pause_ms)


@pytest.mark.timeout(600)
def test_mod_alt_enter_stops_the_turn_and_sends_the_draft(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    session_id, uid = _start_session(
        request,
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        {"redirect": "Stopped the report. Here is the one-line summary."},
    )
    page: Page = request.getfixturevalue("page")
    page.goto(f"{live_server}/c/{session_id}")
    pause_ms = _pause_ms(request)
    _start_long_turn(page, mock_llm_server_url, uid, pause_ms)

    composer = page.get_by_label("Message the agent")
    redirect = f"Stop that, just give me a one-line summary. {uid}redirect"
    composer.fill(redirect)
    page.wait_for_timeout(pause_ms)
    composer.press("ControlOrMeta+Alt+Enter")

    expect(page.get_by_role("button", name="Interrupt", exact=True)).to_be_hidden(timeout=15_000)
    answer = page.locator(_ASSISTANT).filter(has_text="Here is the one-line summary.")
    expect(answer).to_be_visible(timeout=_ANSWER_TIMEOUT_MS)
    expect(page.locator(_USER).last).to_contain_text(redirect)
    expect(page.locator(_ASSISTANT).filter(has_text="finally finished")).to_have_count(0)
    expect(page.get_by_test_id("composer-queued-strip")).to_be_hidden()
    answer.scroll_into_view_if_needed()
    page.wait_for_timeout(3 * pause_ms)


@pytest.mark.parametrize("attempt", range(14))
@pytest.mark.timeout(600)
def test_queued_row_interrupts_and_sends_that_message_first(
    attempt: int,
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    session_id, uid = _start_session(
        request,
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        {
            "later": "Tests written.",
            "fixup": "Build fixed first.",
        },
    )
    page: Page = request.getfixturevalue("page")
    # Queue busy follow-ups instead of steering them (Always steer defaults on).
    page.add_init_script("localStorage.setItem('omnigent:always-steer', 'false')")
    page.add_init_script(_WATCH)
    page.goto(f"{live_server}/c/{session_id}")
    pause_ms = _pause_ms(request)
    _start_long_turn(page, mock_llm_server_url, uid, pause_ms)

    composer = page.get_by_label("Message the agent")
    send = page.get_by_role("button", name="Send", exact=True)
    strip = page.get_by_test_id("composer-queued-strip")
    composer.fill(f"Then write the tests. {uid}later")
    send.click()
    expect(strip).to_be_visible(timeout=15_000)
    composer.fill(f"Actually, fix the build first. {uid}fixup")
    send.click()
    rows = strip.get_by_role("listitem")
    expect(rows).to_have_count(2)
    page.wait_for_timeout(pause_ms)

    interrupt_and_send = rows.nth(1).get_by_role(
        "button", name="Interrupt and send queued message"
    )
    interrupt_and_send.hover()
    expect(
        page.locator("[data-slot=tooltip-content]", has_text="Interrupt and send")
    ).to_be_visible(timeout=5_000)
    page.wait_for_timeout(pause_ms)
    interrupt_and_send.click()

    later_answer = page.locator(_ASSISTANT).filter(has_text="Tests written.")
    expect(later_answer.first).to_be_visible(timeout=_ANSWER_TIMEOUT_MS)
    page.wait_for_timeout(5_000)
    log = page.evaluate("window.__log")
    shown = [json.loads(entry[2]) for entry in log if entry[1] == "SHOWN"]
    doubled = [
        sum("Build fixed first." in bubble[2] and bubble[0] == "assistant" for bubble in bubbles)
        > 1
        for bubbles in shown
    ]
    print("DOUBLED", attempt, any(doubled), "at the end", doubled[-1])
    if any(doubled) or attempt == 0:
        for entry in log:
            print("LOG", attempt, json.dumps(entry)[:6000])
    assert not any(doubled)
