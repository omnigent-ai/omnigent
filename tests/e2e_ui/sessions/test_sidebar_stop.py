"""Browser e2e: a stopped session surfaces the reconnect affordance.

What "stop session" looks like to the user is the agent going away: the
runner tunnel drops, the open chat flips to ``local_stranded`` liveness
(not host-bound → no host to relaunch it), and the composer area swaps in
the "Agent disconnected — click to reconnect" banner
(``data-testid="disconnected-indicator"``). Clicking it opens the
reconnect dialog with the exact ``omnigent run … --resume <id>`` command
to bring the session back from the user's own machine.

The e2e harness binds a tunneled, non-host runner, so the sidebar kebab's
"Stop session" item — gated to host-spawned / claude-native sessions by
``isSessionStoppable`` — isn't offered, and a forwarded ``stop_session``
is a no-op for the openai-agents harness (no external process, and only
host-spawned sessions stop their runner). The observable that the same
liveness chain produces is reproduced here by dropping the runner
directly, then asserting the disconnected → click → reconnect-dialog flow
(the dialog half is not covered by ``test_stale_stream``, which kills the
runner mid-stream and only checks the banner text).
"""

from __future__ import annotations

import os
import re
import signal
import time
from collections.abc import Callable

import httpx
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import _server_state

# Well under the 60 s stream-covered poll, so only a push-driven refresh passes.
OFFLINE_BANNER_BOUND_MS = 15_000
# A /health gap longer than the 10 s fallback shows the stream-covered poll is in effect.
SLOW_POLL_QUIET_S = 12.0


def _expects_stream_covered_poll(base_url: str) -> bool:
    """Whether this UI and server pair slows the /health poll.

    Backcompat cells serve an older bundle (``OMNIGENT_WEB_UI_DIST``) or run an
    older server without ``reduced_ui_polling``; both keep the 10 s poll.

    :param base_url: The server under test.
    :returns: ``True`` when the current UI runs against a server with the flag on.
    """
    if os.environ.get("OMNIGENT_WEB_UI_DIST"):
        return False
    info = httpx.get(f"{base_url}/v1/info", timeout=5).json()
    return (info.get("features") or {}).get("reduced_ui_polling") is True


def test_stopped_session_shows_reconnect_affordance(
    page: Page,
    seeded_session: tuple[str, str],
    _recover_shared_runner: Callable[[], None],
) -> None:
    """A dropped runner flips the open chat to the reconnect banner + dialog.

    Waits for the frontend's ``/health`` poll to observe the runner online
    first (so the ``starting`` cold-boot grace can't mask the drop — once a
    runner has been seen online, a later offline is a real disconnect),
    kills the runner, then asserts:

    - the "Agent disconnected — click to reconnect" banner appears, and
    - clicking it opens the reconnect dialog carrying the session's
      ``--resume`` command.

    The shared runner is recovered after the offline assertions so later
    tests can reuse it.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session

    # Confirm the frontend observed the runner ONLINE via a successful
    # /health poll before we kill it. Without this the freshly created
    # session could still be inside its 45s cold-boot grace, which would
    # render "Connecting…" instead of the reconnect banner. The health
    # poller fires on mount and reschedules every ~10s; capturing one
    # successful poll proves the frontend saw runner_online=true.
    with page.expect_response(
        lambda r: "/health" in r.url and "session_id" in r.url and r.status == 200,
        timeout=15_000,
    ):
        page.goto(f"{base_url}/c/{session_id}")

    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible()

    health = httpx.get(f"{base_url}/health?session_id={session_id}", timeout=5).json()
    assert health.get("session", {}).get("runner_online") is True, (
        f"runner should be online before the kill, got: {health}"
    )

    if _expects_stream_covered_poll(base_url):
        health_polls: list[float] = [time.monotonic()]
        page.on(
            "request",
            lambda request: "/health" in request.url and health_polls.append(time.monotonic()),
        )
        deadline = time.monotonic() + 45
        while time.monotonic() - health_polls[-1] < SLOW_POLL_QUIET_S:
            assert time.monotonic() < deadline, (
                "the /health poll never slowed to the stream-covered pace"
            )
            page.wait_for_timeout(500)

    os.kill(int(_server_state["runner_pid"]), signal.SIGKILL)
    try:
        # A slowed 60 s poll leaves the socket's 4 s rescan, which re-polls, to
        # show the banner in time; the 10 s fallback also fits the bound.
        indicator = page.get_by_test_id("disconnected-indicator")
        expect(indicator).to_be_visible(timeout=OFFLINE_BANNER_BOUND_MS)
        expect(indicator).to_contain_text(re.compile("disconnected", re.IGNORECASE))

        # Clicking it opens the reconnect dialog with the resume command the
        # user runs to bring the stopped session back.
        indicator.click()
        dialog = page.get_by_test_id("reconnect-session-dialog")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text(session_id)
    finally:
        _recover_shared_runner()
