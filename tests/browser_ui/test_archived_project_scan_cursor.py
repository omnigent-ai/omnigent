"""A failed project-filter scan leaves archived sessions usable until manual retry."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Page, Request, Route, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import (
    appearance_features as appearance_features,
)
from tests.browser_ui.test_sessions_appearance import (
    appearance_url as appearance_url,
)


def test_archived_project_scan_bounds_cycles_and_recovers_on_manual_retry(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
) -> None:
    scan_cursors: list[str | None] = []
    recovered = False
    archived = {
        "id": "archived-member",
        "object": "conversation",
        "title": "Saved archived session",
        "created_at": 1,
        "updated_at": 1,
        "status": "idle",
        "labels": {"omni_project": "Example project"},
        "permission_level": None,
        "archived": True,
    }

    def session_list(request: Request) -> dict[str, object]:
        params = parse_qs(urlparse(request.url).query)
        if params.get("visibility") != ["archived"]:
            return {"object": "list", "data": [], "has_more": False}
        if params.get("limit") == ["100"]:
            after = params.get("after", [None])[0]
            scan_cursors.append(after)
            if not recovered:
                return {
                    "object": "list",
                    "data": [archived],
                    "last_id": "cursor-b" if after == "cursor-a" else "cursor-a",
                    "has_more": True,
                }
        return {"object": "list", "data": [archived], "last_id": archived["id"], "has_more": False}

    browser_contract.json("/v1/sessions", session_list)
    page.clock.install()
    page.goto(f"{appearance_url}/settings/archived")
    failure = page.get_by_role("alert")
    expect(failure).to_contain_text("Couldn't load archived project filters.")
    expect(page.get_by_test_id("archived-row")).to_contain_text("Saved archived session")
    page.clock.fast_forward(10_000)
    expect(failure).to_be_visible()
    assert scan_cursors == [None, "cursor-a", "cursor-b"]
    Path(output_path).mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(Path(output_path) / "bounded-scan-error.png"), full_page=True)

    recovered = True
    page.get_by_role("button", name="Retry project filters").click()
    expect(failure).not_to_be_visible()
    expect(page.get_by_test_id("archived-row")).to_contain_text("Saved archived session")
    page.get_by_test_id("archived-project-filter").click()
    expect(page.get_by_role("option", name="Example project", exact=True)).to_be_visible()
    assert scan_cursors == [None, "cursor-a", "cursor-b", None]


def test_archived_project_filters_recover_after_service_unavailable(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    record_property: Callable[[str, object], None],
) -> None:
    scan_cursors: list[str | None] = []
    list_reads: list[str | None] = []
    recovered = False
    archived = {
        "id": "saved-archive",
        "object": "conversation",
        "title": "Saved archived session",
        "created_at": 1,
        "updated_at": 1,
        "status": "idle",
        "labels": {},
        "permission_level": None,
        "archived": True,
    }
    late_archive = {
        **archived,
        "id": "older-archive",
        "title": "Older archived session",
        "labels": {"omni_project": "Late-page project"},
    }

    def session_list(route: Route) -> None:
        params = parse_qs(urlparse(route.request.url).query)
        if route.request.method != "GET" or params.get("visibility") != ["archived"]:
            route.fallback()
            return
        after = params.get("after", [None])[0]
        is_scan = params.get("limit") == ["100"]
        if is_scan:
            scan_cursors.append(after)
            if not recovered:
                route.fulfill(status=503, json={"error": "Service temporarily unavailable"})
                return
        else:
            list_reads.append(after)
        row = late_archive if is_scan and after == archived["id"] else archived
        route.fulfill(
            json={
                "object": "list",
                "data": [row],
                "first_id": row["id"],
                "last_id": row["id"],
                "has_more": is_scan and after is None,
            }
        )

    browser_contract.route("**/v1/sessions?**", session_list)
    # Keep the real retry delay and budget: initial request plus three retries.
    with page.expect_response(
        lambda response: response.status == 503 and len(scan_cursors) == 4,
        timeout=20_000,
    ):
        page.goto(f"{appearance_url}/settings/archived")
        expect(page.get_by_test_id("archived-row")).to_contain_text("Saved archived session")
    assert scan_cursors == [None] * 4
    assert list_reads == [None]
    record_property("failed_scan_cursors", json.dumps(scan_cursors))
    record_property("archived_list_reads_before_retry", len(list_reads))

    failure = page.get_by_role("alert")
    expect(failure).to_contain_text("Couldn't load archived project filters.")
    expect(page.get_by_test_id("archived-row")).to_contain_text("Saved archived session")
    page.clock.install()
    page.clock.fast_forward(10_000)
    expect(failure).to_be_visible()
    assert scan_cursors == [None] * 4

    recovered = True
    page.get_by_role("button", name="Retry project filters").click()
    expect(failure).not_to_be_visible()
    page.get_by_test_id("archived-project-filter").click()
    expect(page.get_by_role("option", name="Late-page project", exact=True)).to_be_visible()
    expect(page.get_by_test_id("archived-row")).to_contain_text("Saved archived session")
    assert scan_cursors == [None] * 5 + [archived["id"]]
    assert list_reads == [None]
    record_property("recovered_scan_cursors", json.dumps(scan_cursors))
    record_property("archived_list_reads_after_retry", len(list_reads))
