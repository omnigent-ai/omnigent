"""Archived project folders skip live-only pages and stop on cursor cycles."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, Route, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import (
    appearance_features as appearance_features,
)
from tests.browser_ui.test_sessions_appearance import (
    appearance_url as appearance_url,
)


@pytest.mark.parametrize("outcome", ["reaches-archive", "cursor-cycle", "cancel"])
def test_archived_project_folder_skips_live_pages_and_bounds_cycles(
    page: Page,
    appearance_url: str,
    appearance_features: dict[str, bool],
    browser_contract: BrowserContract,
    outcome: str,
) -> None:
    cycle = outcome == "cursor-cycle"
    appearance_features["sidebar_grouping_ui"] = True
    requested: list[str | None] = []
    browser_contract.json(
        "/v1/sessions/projects",
        [{"id": "project-1", "name": "Example project"}],
    )

    def session_list(request: Request) -> dict[str, object]:
        params = parse_qs(urlparse(request.url).query)
        after = params.get("after", [None])[0]
        if params.get("project") != ["Example project"]:
            return {"object": "list", "data": [], "has_more": False}
        requested.append(after)
        page_number = {None: 0, "cursor-a": 1, "cursor-b": 2}[after]
        archived = not cycle and page_number == 2
        return {
            "object": "list",
            "data": [
                {
                    "id": f"member-{page_number}",
                    "object": "conversation",
                    "title": "Archived target" if archived else f"Live page {page_number + 1}",
                    "created_at": page_number + 1,
                    "updated_at": page_number + 1,
                    "status": "idle",
                    "project_id": "project-1",
                    "labels": {},
                    "permission_level": None,
                    "archived": archived,
                }
            ],
            "first_id": f"member-{page_number}",
            "last_id": "cursor-a"
            if cycle and page_number == 2
            else f"cursor-{('a', 'b', 'c')[page_number]}",
            "has_more": cycle or page_number < 2,
        }

    browser_contract.json("/v1/sessions", session_list)
    held_pages: list[Route] = []
    if outcome == "cancel":

        def hold_next_page(route: Route) -> None:
            params = parse_qs(urlparse(route.request.url).query)
            if params.get("project") == ["Example project"] and params.get("after") == [
                "cursor-a"
            ]:
                requested.append("cursor-a")
                held_pages.append(route)
                return
            route.fallback()

        browser_contract.route(
            re.compile(rf"^{re.escape(browser_contract.base_url)}/v1/sessions\?"),
            hold_next_page,
        )
    page.add_init_script("localStorage.setItem('omnigent:session-filter', 'archived');")
    page.goto(appearance_url)
    folder = page.get_by_role("button", name="Example project", exact=True)
    expect(folder).to_be_visible()
    toggle = folder.locator("[data-section-toggle]").first
    if outcome == "cancel":
        with page.expect_request(
            lambda request: parse_qs(urlparse(request.url).query).get("after") == ["cursor-a"]
        ) as pending:
            toggle.click()
        with page.expect_event(
            "requestfailed", predicate=lambda request: request == pending.value
        ):
            page.get_by_role("link", name="Settings", exact=True).click()
        assert pending.value.failure == "net::ERR_ABORTED"
        held_pages[0].abort()
        assert requested == [None, "cursor-a"]
        return

    toggle.click()

    if cycle:
        expect(page.get_by_text("Couldn't load sessions.")).to_be_visible()
        assert requested == [None, "cursor-a", "cursor-b"]
    else:
        expect(page.get_by_text("Archived target", exact=True)).to_be_visible()
        assert requested == [None, "cursor-a", "cursor-b"]
