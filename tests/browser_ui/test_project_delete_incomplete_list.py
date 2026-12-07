"""Deleting a project must stop before writes when its member scan cycles."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Page, Request, Route, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_url


def test_delete_reports_incomplete_membership_without_writing(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
) -> None:
    pages = ["cursor-a", "cursor-b", "cursor-a"]
    member_cursors: list[str | None] = []
    destructive_requests: list[str] = []
    browser_contract.json(
        "/v1/sessions/projects",
        [{"id": "project-1", "name": "Example project"}],
    )

    def session_list(request: Request) -> dict[str, object]:
        params = parse_qs(urlparse(request.url).query)
        if "pinned" in params:
            return {"object": "list", "data": [], "has_more": False}
        if params.get("project") != ["Example project"]:
            return {"object": "list", "data": [], "has_more": False}
        after = params.get("after", [None])[0]
        member_cursors.append(after)
        page_number = 0 if after is None else 1 if after == "cursor-a" else 2
        return {
            "object": "list",
            "data": [
                {
                    "id": f"member-{page_number}",
                    "object": "conversation",
                    "title": f"Member {page_number}",
                    "created_at": page_number + 1,
                    "updated_at": page_number + 1,
                    "status": "idle",
                    "project_id": "project-1",
                    "labels": {},
                    "permission_level": None,
                }
            ],
            "first_id": f"member-{page_number}",
            "last_id": pages[page_number],
            "has_more": True,
        }

    browser_contract.json("/v1/sessions", session_list)

    def record_writes(route: Route) -> None:
        if route.request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            destructive_requests.append(f"{route.request.method} {urlparse(route.request.url).path}")
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        route.fallback()

    resource_routes = re.compile(
        rf"^{re.escape(browser_contract.base_url)}/v1/(?:sessions|projects)(?:/[^?]*)?(?:\?.*)?$"
    )
    browser_contract.route(resource_routes, record_writes)

    page.goto(appearance_url)
    project = page.get_by_text("Example project", exact=True)
    expect(project).to_be_visible()
    project.click(button="right")
    page.get_by_test_id("delete-project").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="Delete project").click()

    expect(page.get_by_role("alert")).to_contain_text("incomplete page")
    assert member_cursors == [None, "cursor-a", "cursor-b"]
    assert destructive_requests == []
