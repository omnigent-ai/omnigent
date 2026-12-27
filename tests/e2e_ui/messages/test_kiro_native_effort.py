"""E2E: a kiro-native session offers kiro's effort ladder and applies a pick live.

User journey (real web SPA → server → runner → kiro-native bridge → tmux TUI):

1. open a running kiro-native session;
2. the composer's config gear offers an Effort section with kiro's ladder
   (``low`` … ``max``);
3. picking ``max`` persists ``reasoning_effort == "max"`` on the session and
   types ``/effort max`` into the running kiro TUI;
4. after a reload the dial still shows ``max``.

The real ``kiro-cli`` authenticates against Kiro's backend and cannot run in
CI, so this reuses the fake TUI from ``test_kiro_concurrent_permissions``,
taught to acknowledge ``/effort <level>`` the way the real CLI changes the
current session's effort.
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until

from .test_kiro_concurrent_permissions import (
    _FAKE_KIRO_SOURCE,
    _kiro_pane_text,
)
from .test_kiro_concurrent_permissions import (
    kiro_shim_processes as _kiro_shim_processes,
)
from .test_kiro_concurrent_permissions import (
    kiro_shim_session as _kiro_shim_session,
)

kiro_shim_session = _kiro_shim_session
kiro_shim_processes = _kiro_shim_processes

_COMPOSER_PLACEHOLDER = "Send a message…"
_KIRO_LADDER = ("low", "medium", "high", "xhigh", "max")


def _effort_aware_shim() -> str:
    """The fake kiro TUI, extended to acknowledge ``/effort <level>``."""
    submit_anchor = '        self.turn += 1\n        self.transcript.append("> " + text[:64])'
    assert _FAKE_KIRO_SOURCE.count(submit_anchor) == 1
    return _FAKE_KIRO_SOURCE.replace(
        submit_anchor,
        """        if text.startswith("/effort "):
            self.transcript.append("Effort set to " + text.split(None, 1)[1])
            self.render()
            return
"""
        + submit_anchor,
    )


def _wait_for_session_effort(
    base_url: str, session_id: str, expected: str, timeout_s: float = 30.0
) -> None:
    """Poll the session row until its ``reasoning_effort`` reaches *expected*."""
    deadline = time.monotonic() + timeout_s
    last: object = None
    while time.monotonic() < deadline:
        resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
        resp.raise_for_status()
        last = resp.json().get("reasoning_effort")
        if last == expected:
            return
        time.sleep(0.25)
    raise AssertionError(
        f"session {session_id} never persisted reasoning_effort={expected!r} (last={last!r})"
    )


def _open_effort_menu(page: Page) -> None:
    gear = page.get_by_test_id("composer-config-gear")
    expect(gear).to_be_enabled(timeout=60_000)
    gear.click()
    page.get_by_test_id("composer-agent-edit").click()
    expect(page.get_by_test_id("composer-agent-efforts")).to_be_visible()


@pytest.mark.timeout(300)
@pytest.mark.parametrize("kiro_shim_session", [_effort_aware_shim()], indirect=True, ids=["kiro"])
def test_kiro_effort_pick_reaches_the_live_tui(
    kiro_shim_session: tuple[str, str, Path], page: Page
) -> None:
    """Picking an effort in the web UI switches the running kiro TUI.

    A failure means the kiro effort dial is hidden, offers the wrong ladder,
    never persists the pick, or the runner never types ``/effort`` into kiro.
    """
    base_url, session_id, bridge_dir = kiro_shim_session
    # The kiro terminal must be up before a live switch can be typed into it.
    poll_until(
        lambda: "ask a question or describe a task" in _kiro_pane_text(bridge_dir),
        timeout_s=120.0,
    )

    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_placeholder(_COMPOSER_PLACEHOLDER)).to_be_visible(timeout=60_000)
    _open_effort_menu(page)
    for level in _KIRO_LADDER:
        expect(page.get_by_test_id(f"composer-agent-effort-{level}")).to_be_visible()
    page.get_by_test_id("composer-agent-effort-max").click()

    _wait_for_session_effort(base_url, session_id, "max")
    poll_until(lambda: "Effort set to max" in _kiro_pane_text(bridge_dir), timeout_s=30.0)

    page.reload()
    expect(page.get_by_placeholder(_COMPOSER_PLACEHOLDER)).to_be_visible(timeout=60_000)
    _open_effort_menu(page)
    expect(page.get_by_test_id("composer-agent-effort-max")).to_have_attribute(
        "aria-checked", "true"
    )
