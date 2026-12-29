"""E2E: a message waiting for an offline host survives the phone app being closed.

On the iOS app, a message sent to a session whose host is offline (a stopped
sandbox, or a host that went away) waits in the composer's queue as "Waiting for
host". Closing the app right after must not lose it: the next launch offers the
text back in that session's composer.

The host is a real host daemon that the test kills, so the server's own
``host_offline`` refusal puts the message on hold. Closing the app is a new
browser context that keeps the old one's cookies and localStorage but starts with
empty sessionStorage, as a relaunched WKWebView does. Desktop Chromium at a phone
profile, with the iOS bridge injected, stands in for the native shell.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner

# Short real reconnect waits, so the server refuses the held send in seconds.
_SERVER_BOOTSTRAP = (
    "from omnigent.server.routes import sessions\n"
    "sessions._HOST_RECONNECT_GRACE_S = 1.0\n"
    "sessions._HOST_BOUND_RUNNER_CONNECT_GRACE_S = 1.0\n"
    "from omnigent.cli import cli\n"
    "cli()\n"
)

_IOS_SHELL_INIT_SCRIPT = """
window.omnigentNative = {
  kind: "ios",
  setBadgeCount: function () {},
  notify: function () { return Promise.resolve(false); },
  onNotificationActivated: function () { return function () {}; },
  onOpenPath: function () { return function () {}; },
  onNativeInsets: function () { return function () {}; },
  onSidebarDrag: function () { return function () {}; },
  onViewModeChanged: function () { return function () {}; },
  setViewMode: function () {},
  setServerSwitcherHidden: function () {},
  setSidebarOpen: function () {},
};
"""

_PHONE_VIEWPORT = {"width": 390, "height": 844}
_COMPOSER = 'textarea[aria-label="Message the agent"]'
_TIMEOUT_MS = 30_000


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise AssertionError(f"condition was not met within {timeout}s")


def _open_app(
    browser: Browser, storage_state: object | None = None
) -> tuple[BrowserContext, Page]:
    """Launch the phone app: a fresh context, optionally with an earlier launch's storage."""
    record_dir = os.environ.get("OMNIGENT_E2E_RECORD_DIR")
    recording = (
        {"record_video_dir": record_dir, "record_video_size": _PHONE_VIEWPORT}
        if record_dir
        else {}
    )
    context = browser.new_context(
        viewport=_PHONE_VIEWPORT,
        is_mobile=True,
        has_touch=True,
        storage_state=storage_state,  # type: ignore[arg-type]
        **recording,  # type: ignore[arg-type]
    )
    context.add_init_script(_IOS_SHELL_INIT_SCRIPT)
    return context, context.new_page()


def test_message_waiting_for_host_survives_closing_the_ios_app(
    browser: Browser,
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """A held message comes back in the composer after the app is closed and reopened."""
    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    with (
        server_runner(tmp_path, server_bootstrap=_SERVER_BOOTSTRAP) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60.0, trust_env=False) as client,
    ):
        stack.start_host(
            env={
                "OMNIGENT_RUNNER_ZYGOTE": "0",
                "ANTHROPIC_API_KEY": "mock-key",
                "ANTHROPIC_BASE_URL": mock_llm_server_url,
            }
        )

        def hosts() -> list[dict]:
            response = client.get("/v1/hosts")
            response.raise_for_status()
            return response.json()["hosts"]

        _wait_until(lambda: any(host["status"] == "online" for host in hosts()))
        [host] = [host for host in hosts() if host["status"] == "online"]
        host_id = host["host_id"]
        session_id = create_native_session(
            client,
            stack.base_url,
            harness="claude",
            metadata={"host_id": host_id, "workspace": str(stack.workspace)},
        )["session_id"]

        # The host goes away, as when its sandbox stops.
        assert stack.host is not None
        stack.host.kill()
        stack.host.wait(timeout=10.0)
        _, survivors = reap_leaked_omnigent_processes(stack.runner_home / ".omnigent", timeout=2.0)
        assert not survivors
        _wait_until(
            lambda: any(h["host_id"] == host_id and h["status"] == "offline" for h in hosts())
        )

        prompt = f"relaunch-sentinel {uuid.uuid4().hex[:8]} summarize the overnight alerts"
        context, page = _open_app(browser)
        page.goto(f"{stack.base_url}/c/{session_id}")
        composer = page.locator(_COMPOSER)
        expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
        composer.tap()
        composer.fill(prompt)
        page.get_by_role("button", name="Send", exact=True).tap()
        expect(
            page.get_by_test_id("composer-queued-strip").get_by_text(
                "Waiting for host", exact=True
            )
        ).to_be_visible(timeout=_TIMEOUT_MS)
        expect(composer).to_have_value("")
        page.wait_for_timeout(1_000)
        page.screenshot(path=str(output / "held-send-before-close.png"))

        # Close the app right away; the next launch keeps only what the WebView persists.
        persisted = context.storage_state()
        context.close()

        relaunched, page = _open_app(browser, storage_state=persisted)
        try:
            page.goto(f"{stack.base_url}/c/{session_id}")
            composer = page.locator(_COMPOSER)
            expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
            page.wait_for_timeout(3_000)
            page.screenshot(path=str(output / "held-send-after-relaunch.png"))
            expect(composer).to_have_value(prompt, timeout=_TIMEOUT_MS)
        finally:
            relaunched.close()

        # Nothing reached the session while its host was away.
        items = client.get(f"/v1/sessions/{session_id}/items").json()["data"]
        assert not [item for item in items if item["type"] == "message"]
