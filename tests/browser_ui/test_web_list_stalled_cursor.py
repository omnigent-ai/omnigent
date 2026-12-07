"""Real list, search and project UI queries retain rows when cursors stop progressing."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import (
    appearance_features as appearance_features,
)
from tests.browser_ui.test_sessions_appearance import (
    appearance_url as appearance_url,
)


def _page_rows(page_number: int, scope: str) -> list[dict[str, object]]:
    first = page_number * 30
    return [
        {
            "id": f"{first + index + 1:032x}",
            "object": "conversation",
            "title": f"Page {page_number + 1} row {index + 1:02d}",
            "created_at": first + index + 1,
            "updated_at": first + index + 1,
            "status": "idle",
            "labels": {},
            "project_id": "project-1" if scope == "project" else None,
            "permission_level": None,
        }
        for index in range(8 if scope == "search" else 30)
    ]


@pytest.mark.parametrize("scope", ["conversation", "search", "project"])
@pytest.mark.parametrize(
    "cursors",
    [["cursor-a", "cursor-a"], ["cursor-a", "cursor-b", "cursor-a"]],
    ids=["repeated-cursor", "cursor-cycle"],
)
def test_lists_keep_loaded_rows_and_bound_repeated_cursors(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    scope: str,
    cursors: list[str],
) -> None:
    requested: list[str | None] = []

    def session_list(request: Request) -> dict[str, object]:
        params = parse_qs(urlparse(request.url).query)
        targeted = (
            params.get("search_query") == ["Page"]
            if scope == "search"
            else params.get("project") == ["Example project"]
            if scope == "project"
            else params.get("visibility") == ["mine"] and "pinned" not in params
        )
        if not targeted:
            return {"object": "list", "data": [], "has_more": False}
        after = params.get("after", [None])[0]
        requested.append(after)
        page_number = {None: 0, "cursor-a": 1, "cursor-b": 2}[after]
        rows = _page_rows(page_number, scope)
        return {
            "object": "list",
            "data": rows,
            "first_id": rows[0]["id"],
            "last_id": cursors[page_number],
            "has_more": True,
        }

    browser_contract.json("/v1/sessions", session_list)
    if scope == "project":
        browser_contract.json(
            "/v1/sessions/projects",
            [{"id": "project-1", "name": "Example project"}],
        )
        page.add_init_script("localStorage.setItem('omnigent:project-folder-collapse', 'false')")
    page.clock.install()
    page.goto(appearance_url)
    if scope == "search":
        page.get_by_role("button", name="Search", exact=True).click()
        page.get_by_test_id("command-palette-input").fill("Page")
        page.clock.fast_forward(350)
        surface = page.get_by_role("dialog")
    else:
        if scope == "project":
            page.get_by_role("button", name="Example project", exact=True).locator(
                "[data-section-toggle]"
            ).first.click()
        surface = page.get_by_test_id("sidebar-conversation-list").locator(
            "xpath=ancestor::nav[1]"
        )

    expect(surface.get_by_text("Page 1 row 01", exact=True)).to_be_attached()
    for page_number in range(1, len(cursors)):
        if scope == "search":
            surface.get_by_role("option", name="Show more", exact=True).click()
        else:
            surface.evaluate("element => element.scrollTo(0, element.scrollHeight)")
        expect(surface.get_by_text(f"Page {page_number + 1} row 01", exact=True)).to_be_attached()

    expect(surface.get_by_text("Page 1 row 01", exact=True)).to_be_attached()
    if scope == "search":
        expect(surface.get_by_role("option", name="Show more", exact=True)).to_have_count(0)
    else:
        surface.evaluate("element => element.scrollTo(0, element.scrollHeight)")
    page.clock.fast_forward(1000)
    assert requested == [None, *cursors[:-1]]
