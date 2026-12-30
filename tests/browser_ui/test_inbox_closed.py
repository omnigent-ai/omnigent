"""Browser journey for undoing Inbox dismissals and browsing Closed items."""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, Route, expect

from tests.browser_ui.chat.session_contract import chat_session_handle, list_payload
from tests.browser_ui.conftest import BrowserContract


@pytest.mark.timeout(90)
def test_dismiss_undo_and_closed_history(page: Page, browser_contract: BrowserContract) -> None:
    """Failed dismissal offers no Undo; Undo restores; Closed lists outcomes and reopens."""
    with contextmanager(chat_session_handle)(page, browser_contract):
        contract = browser_contract
        now = int(time.time())
        next_resolved_at = now - 60
        contract.json(
            "/v1/info", {"single_user": True, "inbox_items_available": True, "features": {}}
        )
        contract.json("/v1/sessions", list_payload([]))
        items = [
            {
                "id": "followup",
                "kind": "followup",
                "title": "Review the rollout plan",
                "body_md": "Check the rollout before continuing.",
                "links": [],
                "actions": [],
                "source_session_id": "session-one",
                "status": "read",
                "resolution": "none",
                "created_at": now - 600,
            },
            {
                "id": "acted",
                "kind": "info",
                "title": "Choose a rollout stage",
                "body_md": "A stage was selected.",
                "links": [],
                "actions": [{"label": "Ramp to 50%", "prompt": "Continue"}],
                "source_session_id": "session-two",
                "status": "done",
                "resolution": "action_taken",
                "resolution_action": 0,
                "resolved_at": now - 1200,
                "created_at": now - 2400,
            },
            {
                "id": "withdrawn",
                "kind": "reminder",
                "title": "Check staging alerts",
                "body_md": "The alert cleared before you looked.",
                "links": [],
                "actions": [],
                "source_session_id": "session-three",
                "status": "done",
                "resolution": "withdrawn",
                "resolved_at": now - 1800,
                "created_at": now - 3600,
            },
        ]
        requests: list[list[str]] = []
        patches: list[dict[str, Any]] = []
        fail_next_patch = True

        def list_items(request: Request) -> dict[str, Any]:
            statuses = parse_qs(urlparse(request.url).query).get("status", [])
            requests.append(statuses)
            return {
                "data": [item.copy() for item in items if item["status"] in statuses],
                "next_cursor": None,
                "unread_count": 0,
            }

        def update_item(route: Route) -> None:
            nonlocal fail_next_patch, next_resolved_at
            if route.request.method != "PATCH":
                route.fallback()
                return
            if fail_next_patch:
                fail_next_patch = False
                route.fulfill(status=500, json={"detail": "synthetic failure"})
                return
            request = route.request
            body = request.post_data_json
            patches.append(body)
            item_id = request.url.rsplit("/", 1)[-1]
            item = next(item for item in items if item["id"] == item_id)
            item["resolution"] = body["resolution"]
            if body["resolution"] == "none":
                item["status"] = "read"
                item["resolved_at"] = None
            else:
                item["status"] = "dismissed"
                next_resolved_at += 10
                item["resolved_at"] = next_resolved_at
            route.fulfill(status=200, json={**item, "unread_count": 0})

        contract.json("/v1/inbox/items", list_items)
        contract.route(re.compile(r"/v1/inbox/items/[^/?]+$"), update_item)
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{contract.base_url}/inbox")
        card = page.get_by_test_id("inbox-suggestion").filter(has_text="Review the rollout plan")
        expect(card).to_be_visible()
        assert requests and all("done" not in statuses for statuses in requests)

        # A failed dismissal restores the card and does not offer Undo.
        card.get_by_role("button", name=re.compile("Review the rollout plan")).click()
        card.get_by_role("button", name="Dismiss", exact=True).click()
        expect(card).to_be_visible()
        expect(page.get_by_role("button", name="Undo", exact=True)).to_have_count(0)

        # A saved dismissal offers Undo in a toast, which reopens the item.
        card.get_by_role("button", name="Dismiss", exact=True).click()
        undo = page.get_by_role("button", name="Undo", exact=True)
        expect(undo).to_be_visible()
        undo.click()
        expect(card).to_be_visible()
        if card.get_attribute("data-expanded") == "false":
            card.get_by_role("button", name=re.compile("Review the rollout plan")).click()

        # Dismiss again, then inspect Closed history ordered last closed first.
        card.get_by_role("button", name="Dismiss", exact=True).click()
        expect(undo).to_be_visible()
        page.get_by_role("tab", name="Closed").click()
        closed = page.get_by_test_id("inbox-closed-suggestion")
        expect(closed).to_have_count(3)
        assert any("done" in statuses and "dismissed" in statuses for statuses in requests)
        expect(closed.nth(0)).to_contain_text("Review the rollout plan")
        expect(closed.nth(0)).to_contain_text("Dismissed")
        expect(closed.nth(1)).to_contain_text("You chose")
        expect(closed.nth(2)).to_contain_text("Withdrawn by the session")
        for index in range(3):
            if closed.nth(index).get_attribute("data-expanded") == "false":
                closed.nth(index).get_by_role("button").first.click()
        expect(closed.nth(0).get_by_role("button", name="Reopen")).to_be_visible()
        expect(closed.nth(1).get_by_role("button", name="Reopen")).to_have_count(0)
        expect(closed.nth(2).get_by_role("button", name="Reopen")).to_have_count(0)

        # Reopen puts the dismissed item back in All.
        closed.nth(0).get_by_role("button", name="Reopen").click()
        expect(closed).to_have_count(2)
        page.get_by_role("tab", name="All", exact=True).click()
        expect(page.get_by_role("tab", name="All", exact=True)).to_have_attribute(
            "aria-selected", "true"
        )
        expect(card).to_be_visible()

        # A return visit does not stay on Closed.
        page.get_by_role("tab", name="Closed").click()
        page.reload()
        expect(page.get_by_role("tab", name="All", exact=True)).to_have_attribute(
            "aria-selected", "true"
        )
        assert [patch["resolution"] for patch in patches] == ["not_now", "none", "not_now", "none"]
