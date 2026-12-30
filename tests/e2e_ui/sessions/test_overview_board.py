"""The Overview combines sessions from projects and opens an editable brief."""

from __future__ import annotations

import contextlib
import json
import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui._quick_pick_palette import enable_quick_pick_palette, run_palette_command
from tests.e2e_ui.approvals.test_ask_user_question import (
    _pending_elicitations,
    _post_ask_user_question,
)
from tests.e2e_ui.conftest import _build_hello_world_bundle, fetch_with_retry
from tests.e2e_ui.sessions._sidebar_helpers import patch_session


@pytest.fixture
def overview_sessions(live_server: str) -> Iterator[tuple[str, dict[str, str]]]:
    suffix = uuid.uuid4().hex[:6]
    projects: list[str] = []
    sessions: dict[str, str] = {}
    try:
        for name in ("Payments", "Checkout"):
            response = httpx.post(
                f"{live_server}/v1/projects", json={"name": f"{name} {suffix}"}, timeout=10
            )
            response.raise_for_status()
            projects.append(response.json()["id"])
        for title, project in (
            ("Payment question", projects[0]),
            ("Checkout question", projects[1]),
            ("Audit run 1", projects[0]),
            ("Audit run 2", projects[0]),
            ("Unfiled work", None),
        ):
            response = post_session_bundle(
                httpx.post, f"{live_server}/v1/sessions", _build_hello_world_bundle(), timeout=30
            )
            response.raise_for_status()
            session_id = response.json()["session_id"]
            sessions[title] = session_id
            fields: dict[str, object] = {"title": title}
            if project:
                fields["project_id"] = project
            patch_session(live_server, session_id, **fields)
        sessions["payments_project"] = f"Payments {suffix}"
        sessions["checkout_project"] = f"Checkout {suffix}"
        yield live_server, sessions
    finally:
        for title, session_id in sessions.items():
            if title.endswith("_project"):
                continue
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10)
        for project_id in projects:
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{live_server}/v1/projects/{project_id}", timeout=10)


def _screenshot(page: Page, name: str) -> None:
    if directory := os.environ.get("E2E_SCREENSHOT_DIR"):
        page.screenshot(path=Path(directory) / name, animations="disabled")


def test_overview_board_across_projects_and_brief(
    page: Page, overview_sessions: tuple[str, dict[str, str]]
) -> None:
    base_url, sessions = overview_sessions
    page.set_viewport_size({"width": 1600, "height": 900})
    holders: list[dict] = [{}, {}]
    threads = []
    try:
        for title, holder in zip(("Payment question", "Checkout question"), holders, strict=True):
            session_id = sessions[title]
            threads.append(_post_ask_user_question(base_url, session_id, holder))
            poll_until(
                lambda session_id=session_id: bool(_pending_elicitations(base_url, session_id))
            )

        labeled: list[str] = []

        def label_runs(route: Route) -> None:
            # Run labels are server-owned; supply them in the list response for these two rows.
            response = fetch_with_retry(route)
            body = response.json()
            for row in body.get("data", []):
                if row["id"] == sessions["Payment question"]:
                    row["updated_at"] -= 120
                if row["id"] == sessions["Checkout question"]:
                    row["updated_at"] -= 60
                if row["id"] in (sessions["Audit run 1"], sessions["Audit run 2"]):
                    labeled.append(row["id"])
                    row["labels"].update(
                        {
                            "omnigent.scheduled_task_origin": "audit",
                            "omnigent.scheduled_task_initial_run": row["id"],
                        }
                    )
            route.fulfill(response=response, body=json.dumps(body))

        page.route(re.compile(r"/v1/sessions(?:\?.*)?$"), label_runs)
        page.route_web_socket(re.compile(r"/v1/sessions/updates"), lambda socket: None)

        enable_quick_pick_palette(page)
        page.goto(base_url)
        expect(page.get_by_role("heading", name="What should we build?")).to_be_visible(
            timeout=30_000
        )
        expect(page.get_by_test_id("overview-nav")).to_have_count(0)
        run_palette_command(page, "Override UI feature flag", "Override UI feature flag")
        flags = page.get_by_role("combobox", name="UI feature flags")
        expect(flags).to_be_visible()
        flags.fill("Overview page")
        page.get_by_role("option", name=re.compile(r"^Overview page")).click()
        with page.expect_navigation():
            page.get_by_role("option", name=re.compile(r"^On\b")).click()
        page.get_by_test_id("overview-nav").click()
        board = page.get_by_test_id("project-kanban-board")
        expect(board).to_be_visible(timeout=30_000)
        attention = page.get_by_test_id("kanban-column-Needs attention")
        expect(attention.get_by_test_id("kanban-card").first).to_contain_text("Payment question")
        for title, project in (
            ("Payment question", sessions["payments_project"]),
            ("Checkout question", sessions["checkout_project"]),
        ):
            card = attention.get_by_test_id("kanban-card").filter(has_text=title)
            expect(card).to_be_visible()
            expect(card).to_contain_text(project)
            expect(card).to_contain_text("Which option do you prefer?")
        done = page.get_by_test_id("kanban-column-Done")
        expect(done.get_by_test_id("kanban-card").filter(has_text="Unfiled work")).to_be_visible()
        assert set(labeled) == {sessions["Audit run 1"], sessions["Audit run 2"]}, labeled
        expect(done.get_by_test_id("kanban-card-runs")).to_have_text("2 runs")
        _screenshot(page, "overview.png")

        search = page.get_by_role("searchbox", name="Filter sessions")
        search.fill("Audit run 1")
        expect(done.get_by_test_id("kanban-card")).to_have_count(1)
        expect(done.get_by_test_id("kanban-card")).to_contain_text("Audit run 1")
        expect(done.get_by_test_id("kanban-card-runs")).to_have_count(0)
        search.fill("")

        page.get_by_role("button", name="Brief me").click()
        expect(page).to_have_url(re.compile(r"/\?prompt="))
        composer = page.get_by_role("textbox", name="Describe a task to start a new session…")
        expect(composer).to_contain_text("Brief me on all of my sessions")
        _screenshot(page, "brief.png")

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{base_url}/overview")
        mobile_tab = page.get_by_test_id("kanban-lane-tab-Needs attention")
        expect(mobile_tab).to_have_attribute("data-state", "active", timeout=30_000)
        expect(attention.get_by_test_id("kanban-card")).to_have_count(2)
        expect(attention.get_by_test_id("kanban-card").first).to_contain_text(
            "Which option do you prefer?"
        )
        expect(done).to_have_count(0)
        _screenshot(page, "overview-mobile.png")
    finally:
        for title in ("Payment question", "Checkout question"):
            session_id = sessions[title]
            for elicitation in _pending_elicitations(base_url, session_id):
                with contextlib.suppress(httpx.HTTPError):
                    httpx.post(
                        f"{base_url}/v1/sessions/{session_id}/elicitations/"
                        f"{elicitation['elicitation_id']}/resolve",
                        json={"action": "decline"},
                        timeout=10,
                    )
        for thread in threads:
            thread.join(timeout=5)
