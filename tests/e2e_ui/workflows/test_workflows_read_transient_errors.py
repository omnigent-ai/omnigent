"""E2E: the workflows list rides out a gateway outage and isn't retried when retrying can't help.

The list is read once when ``/workflows`` opens; nothing polls it. A gateway that
answers that one read with 502 for longer than its quick retries last leaves
"Couldn't load workflows." on screen. Once the gateway answers again, the list
should come back without a click. A client error (404) and a server bug (500)
are the opposite case: the same request will fail again, so the page shouldn't
keep sending it.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

pytestmark = pytest.mark.min_server_version("0.23.0")

# The deployment turns on riding out gateway errors (``transient_read_retries``)
# in the features its ``/v1/info`` advertises; a build without the flag ignores it.
_FLAG = "transient_read_retries"
_LIST = "/v1/workflows"
_LOAD_ERROR = "workflows-load-error"
# Longer than the list's own retries last, so the page has given up before the lift.
_OUTAGE_S = 50.0
# The read budget's backoff cap is 30 s, jittered to at most 45 s; plus page time.
_RECOVERS_WITHIN_S = 60.0
# Long enough for the 1 s, 2 s and 4 s retries of the old schedule to have come.
_QUIET_S = 12.0


class _Gateway:
    """Fail the workflows list read until lifted, then pass it through."""

    def __init__(self, status: int, content_type: str, body: str) -> None:
        self.status = status
        self.content_type = content_type
        self.body = body
        self.failing = True
        self.failed: list[float] = []
        self.served: list[float] = []

    def handle(self, route: Route) -> None:
        if route.request.method != "GET" or urlparse(route.request.url).path != _LIST:
            route.continue_()
            return
        if not self.failing:
            self.served.append(time.monotonic())
            route.continue_()
            return
        self.failed.append(time.monotonic())
        route.fulfill(
            status=self.status, headers={"content-type": self.content_type}, body=self.body
        )


def _advertise_flag(route: Route) -> None:
    response = route.fetch()
    info = response.json()
    info["features"] = {**info.get("features", {}), _FLAG: True}
    route.fulfill(response=response, json=info)


def _wait_until(page: Page, done: Callable[[], bool], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        # Wait through Playwright so the route handlers keep answering.
        page.wait_for_timeout(100)


@pytest.fixture
def workflow_name(live_server: str) -> Iterator[str]:
    """A saved workflow for the list to show; yields its name."""
    name = f"Nightly triage {uuid4().hex[:8]}"
    with httpx.Client(base_url=live_server, timeout=10.0) as client:
        response = client.post(
            _LIST, json={"name": name, "description": "Triage new issues.", "steps": []}
        )
        response.raise_for_status()
        workflow_id = response.json()["id"]
        yield name
        client.delete(f"{_LIST}/{workflow_id}")


def _open(page: Page, base_url: str, gateway: _Gateway) -> None:
    page.route(re.compile(r"/v1/info(\?|$)"), _advertise_flag)
    page.route(re.compile(r"/v1/workflows(\?|$)"), gateway.handle)
    page.goto(f"{base_url}/workflows")
    _wait_until(page, lambda: len(gateway.failed) >= 1, timeout_s=60)
    assert gateway.failed, "the workflows list was never read"


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        # An ingress's page: three in a row with no answer between also look like a restart.
        ("text/plain", "Bad Gateway"),
        # A structured 502 from one route, which the restart check leaves alone.
        ("application/json", json.dumps({"detail": "Upstream unavailable."})),
    ],
    ids=["ingress-502", "route-502"],
)
def test_list_recovers_by_itself_after_a_502_outage(
    page: Page, live_server: str, workflow_name: str, content_type: str, body: str
) -> None:
    """A list that gave up during a 502 outage loads by itself once the gateway answers.

    :param page: Playwright page fixture.
    :param live_server: Base URL of the shared server.
    :param workflow_name: A saved workflow the list shows once it loads.
    :param content_type: The 502's content type.
    :param body: The 502's body.
    """
    gateway = _Gateway(502, content_type, body)
    _open(page, live_server, gateway)
    started = gateway.failed[0]
    # Within the read budget the page may still be retrying, or may have given up.
    _wait_until(page, lambda: time.monotonic() - started >= _OUTAGE_S, timeout_s=_OUTAGE_S + 5)

    gateway.failing = False
    lifted = time.monotonic()
    expect(page.get_by_text(workflow_name, exact=True)).to_be_visible(
        timeout=_RECOVERS_WITHIN_S * 1_000
    )
    expect(page.get_by_test_id(_LOAD_ERROR)).to_have_count(0)
    assert gateway.served, "the list showed without being read again"
    # Within the outage the reads backed off: no more than one a second on average.
    assert len(gateway.failed) <= _OUTAGE_S, gateway.failed
    print(
        f"502 reads during the outage at {[round(t - started, 1) for t in gateway.failed]} s; "
        f"recovered {gateway.served[0] - lifted:.1f} s after the lift"
    )


@pytest.mark.parametrize(
    ("status", "expected_reads"),
    [(404, 1), (500, 3)],
    ids=["404-never-retried", "500-retried-twice"],
)
def test_reads_that_cannot_succeed_are_not_repeated(
    page: Page, live_server: str, status: int, expected_reads: int
) -> None:
    """A 404 isn't retried and a 500 gets at most two retries; the page says it failed.

    :param page: Playwright page fixture.
    :param live_server: Base URL of the shared server.
    :param status: The status every read of the list gets.
    :param expected_reads: Reads of the list the page should make in all.
    """
    body = json.dumps({"detail": "Workflows are unavailable."})
    gateway = _Gateway(status, "application/json", body)
    _open(page, live_server, gateway)
    expect(page.get_by_test_id(_LOAD_ERROR)).to_be_visible(timeout=30_000)
    _wait_until(page, lambda: time.monotonic() - gateway.failed[0] >= _QUIET_S, timeout_s=_QUIET_S)
    assert len(gateway.failed) == expected_reads, [t - gateway.failed[0] for t in gateway.failed]
