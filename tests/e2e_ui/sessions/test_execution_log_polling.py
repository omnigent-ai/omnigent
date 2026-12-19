"""Execution-log refresh ownership across close, reopen, and hidden tabs."""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from playwright.sync_api import APIResponse, Page, Route, expect


def test_execution_log_refresh_stops_on_close_and_recovers(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    base_url, session_id = seeded_session

    def append_message(text: str) -> None:
        response = httpx.post(
            f"{base_url}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {"agent": "hello_world", "text": text},
            },
            timeout=10,
        )
        response.raise_for_status()

    for number in range(1, 5):
        append_message(f"Original log page {number}")
    response = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={"type": "external_session_status", "data": {"status": "running"}},
        timeout=10,
    )
    response.raise_for_status()
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items",
        params={"order": "asc", "limit": 200},
        timeout=10,
    )
    response.raise_for_status()
    initial_pages = len(response.json()["data"])
    assert initial_pages >= 4
    requests: list[str | None] = []
    held: list[tuple[Route, APIResponse]] = []
    hold_refresh = False

    def items(route: Route) -> None:
        url = urlparse(route.request.url)
        params = parse_qs(url.query)
        # Leave the chat's own newest-first item requests on the real server.
        if params.get("order") != ["asc"]:
            route.fallback()
            return
        after = params.get("after", [None])[0]
        requests.append(after)
        # Use real server cursors with short pages to expose a multi-page refresh.
        params["limit"] = ["1"]
        upstream = route.fetch(url=url._replace(query=urlencode(params, doseq=True)).geturl())
        assert upstream.ok
        if hold_refresh and after is None:
            held.append((route, upstream))
            return
        route.fulfill(response=upstream)

    page.route(f"**/v1/sessions/{session_id}/items?*", items)
    page.clock.install()
    page.goto(f"{base_url}/c/{session_id}?debug=1")
    page.get_by_test_id("execution-log-row-main").click()
    panel = page.get_by_test_id("execution-logs-panel")
    expect(panel).to_have_attribute("data-state", "open")
    expect(panel.get_by_text("Original log page 4", exact=False)).to_be_visible()
    assert len(requests) == initial_pages
    assert requests[0] is None
    assert all(requests[1:])

    hold_refresh = True
    with page.expect_request(
        lambda request: (
            f"/v1/sessions/{session_id}/items?" in request.url
            and parse_qs(urlparse(request.url).query).get("order") == ["asc"]
        )
    ):
        page.clock.run_for(3_000)
    assert len(held) == 1
    before_close = len(requests)
    panel.get_by_role("button", name="Close", exact=True).click()
    expect(panel).to_have_attribute("data-state", "closed")
    hold_refresh = False
    route, upstream = held.pop()
    route.fulfill(response=upstream)
    page.clock.run_for(9_000)
    # The session stream stays open; let the released HTTP page drain independently.
    page.wait_for_timeout(1_000)
    trailing_requests = requests[before_close:]
    print(f"Execution-log close: {len(trailing_requests)} trailing requests: {trailing_requests}")
    assert not trailing_requests, f"Closed logs continued the refresh: {trailing_requests}"

    append_message("Reopened log recovery")
    page.get_by_test_id("execution-log-row-main").click()
    expect(panel.get_by_text("Original log page 4", exact=False)).to_be_visible()
    page.clock.run_for(3_000)
    expect(panel.get_by_text("Reopened log recovery", exact=False)).to_be_visible()
    assert len(requests) == before_close + initial_pages + 1
    print(
        "Execution-log close: 0 additional pages after releasing the held refresh; "
        f"reopen: {initial_pages} pages refreshed and 1 new page loaded "
        "at the unchanged 3000 ms cadence."
    )

    before_hidden = len(requests)
    page.evaluate("""() => {
        Object.defineProperty(document, "visibilityState", {
            configurable: true, get: () => "hidden",
        });
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    page.clock.run_for(9_000)
    assert len(requests) == before_hidden
    append_message("Visible log recovery")
    page.evaluate("""() => {
        delete document.visibilityState;
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    page.clock.run_for(3_000)
    expect(panel.get_by_text("Visible log recovery", exact=False)).to_be_visible()
    assert len(requests) == before_hidden + initial_pages + 2
    print(
        "Execution-log visibility: 0 requests over 9000 ms hidden; "
        f"{initial_pages + 2} real pages after return."
    )
