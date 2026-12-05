"""A throttled ``/v1/info`` read at page load must not hide server features for good.

The SPA reads ``/v1/info`` once at boot to learn which features the server
enables. If that read is rate limited, the app renders with every feature off.
Once the limit lifts, the features (here, Workflows in the sidebar and the
``/workflows`` route) must come back without a reload.

The 429s a client sees are covered: Omnigent's own (``Retry-After`` plus an
``error`` body), and a platform proxy's small JSON body with no ``Retry-After``
or with ``Retry-After: 1`` on every answer, where the waits must still grow.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass
from typing import Any

import pytest
from playwright.sync_api import Page, Route, expect

pytestmark = pytest.mark.min_server_version("0.23.0")

# How long the limit stays on after the first throttled read. Long enough for
# the degraded page to render and for a client retry to be throttled again.
_THROTTLE_S = 4.0
_PROXY_BODY = {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests"}


@dataclass(frozen=True)
class _Throttle:
    headers: dict[str, str]
    body: dict[str, Any]
    # Keep the limit on until a throttled read comes at least this long after the
    # one before it (the backoff has grown); None lifts it _THROTTLE_S in.
    hold_until_gap_s: float | None = None


_THROTTLES = {
    "omnigent-retry-after": _Throttle(
        {"Retry-After": "2"},
        {
            "error": {
                "code": "rate_limited",
                "message": "Too many requests. Retry after 2 seconds.",
                "limit": {"scope": "user", "limit": 1, "window_s": 1},
            }
        },
    ),
    "proxy-no-retry-after": _Throttle({}, _PROXY_BODY),
    # The platform proxy asks for 1 s on every 429; the waits must still grow.
    "proxy-retry-after-1": _Throttle({"Retry-After": "1"}, _PROXY_BODY, hold_until_gap_s=7.5),
}


def _gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in itertools.pairwise(times)]


@pytest.mark.parametrize("throttle", list(_THROTTLES), ids=list(_THROTTLES))
def test_workflows_return_without_reload_after_info_throttle_lifts(
    page: Page, live_server: str, throttle: str
) -> None:
    base_url = live_server
    limit = _THROTTLES[throttle]
    headers, body = limit.headers, limit.body
    throttled_at: list[float] = []
    passed_at: list[float] = []
    lifted = False

    def handle_info(route: Route) -> None:
        now = time.monotonic()
        if not lifted:
            throttled_at.append(now)
            route.fulfill(status=429, headers=headers, json=body)
        else:
            passed_at.append(now)
            route.continue_()

    page.route("**/v1/info*", handle_info)
    page.goto(f"{base_url}/workflows")

    # Positive evidence the throttled path ran: the boot read got a 429, and the
    # app rendered with features off.
    expect(page.get_by_role("heading", name="Page not found", exact=True)).to_be_visible()
    expect(page.get_by_test_id("workflows-nav")).to_have_count(0)
    assert throttled_at, "the page never read /v1/info"
    # Marks this document; a reload or navigation would drop it.
    page.evaluate("window.__infoThrottleMarker = true")

    if limit.hold_until_gap_s is None:
        remaining = _THROTTLE_S - (time.monotonic() - throttled_at[0])
        if remaining > 0:
            page.wait_for_timeout(remaining * 1000)
        recovery_timeout_ms = 20_000
    else:
        deadline = time.monotonic() + 60
        while (
            max(_gaps(throttled_at), default=0.0) < limit.hold_until_gap_s
            and time.monotonic() < deadline
        ):
            page.wait_for_timeout(100)
        # The next read waits out the grown backoff, up to 45 s.
        recovery_timeout_ms = 55_000
    lifted = True

    # The limit has lifted: Workflows comes back in the same document.
    expect(page.get_by_test_id("workflows-nav")).to_be_visible(timeout=recovery_timeout_ms)
    expect(page.get_by_test_id("new-workflow-button")).to_be_visible()
    expect(page.get_by_role("heading", name="Page not found", exact=True)).to_have_count(0)
    assert page.evaluate("window.__infoThrottleMarker === true"), "the page reloaded"
    assert passed_at, "Workflows came back without a fresh /v1/info read"

    # Retries back off: none comes sooner than the server's Retry-After, or
    # sooner than half the 1 s base delay when there is none.
    reads = throttled_at + passed_at[:1]
    gaps = _gaps(reads)
    min_gap = float(headers["Retry-After"]) if "Retry-After" in headers else 0.5
    assert all(gap >= min_gap - 0.05 for gap in gaps), (
        f"/v1/info retried too fast: gaps {[round(g, 2) for g in gaps]} s, min {min_gap} s"
    )
    # A repeated short Retry-After doesn't hold the retries at that pace.
    if limit.hold_until_gap_s is not None:
        assert max(gaps) >= limit.hold_until_gap_s, (
            f"/v1/info kept retrying at the Retry-After: gaps {[round(g, 2) for g in gaps]} s"
        )
