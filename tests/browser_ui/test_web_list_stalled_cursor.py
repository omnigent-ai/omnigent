"""Browser journey for a session list whose server reuses an older cursor."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_url


@pytest.fixture
def appearance_features() -> dict[str, bool]:
    return {}


def _page_rows(page_number: int) -> list[dict[str, object]]:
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
            "permission_level": None,
        }
        for index in range(30)
    ]


def test_sidebar_keeps_loaded_rows_and_stops_after_a_multi_cursor_cycle(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
) -> None:
    cursors = ["cursor-a", "cursor-b", "cursor-a"]
    requested: list[str | None] = []

    def session_list(request: Request) -> dict[str, object]:
        params = parse_qs(urlparse(request.url).query)
        if "pinned" in params:
            return {"object": "list", "data": [], "has_more": False}
        after = params.get("after", [None])[0]
        requested.append(after)
        page_number = 0 if after is None else 1 if after == "cursor-a" else 2
        rows = _page_rows(page_number)
        return {
            "object": "list",
            "data": rows,
            "first_id": rows[0]["id"],
            "last_id": cursors[page_number],
            "has_more": True,
        }

    browser_contract.json("/v1/sessions", session_list)
    page.goto(appearance_url)
    expect(page.get_by_text("Page 1 row 01", exact=True)).to_be_visible()
    sidebar = page.get_by_test_id("sidebar-conversation-list").locator("xpath=ancestor::nav[1]")

    def response_for(cursor: str):
        def matches(response) -> bool:
            params = parse_qs(urlparse(response.url).query)
            return (
                urlparse(response.url).path == "/v1/sessions"
                and params.get("after") == [cursor]
                and "project" not in params
            )

        return matches

    for cursor in ("cursor-a", "cursor-b"):
        with page.expect_response(response_for(cursor)):
            sidebar.evaluate("element => element.scrollTo(0, element.scrollHeight)")

    expect(page.get_by_text("Page 1 row 01", exact=True)).to_be_attached()
    expect(page.get_by_text("Page 3 row 01", exact=True)).to_be_attached()
    page.wait_for_timeout(250)
    assert requested == [None, "cursor-a", "cursor-b"]
