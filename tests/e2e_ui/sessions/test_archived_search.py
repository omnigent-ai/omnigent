"""Settings › Archived search against the live server, with uuid-suffixed titles."""

from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.sessions._archived_sessions import delete_sessions, seed_archived_session
from tests.e2e_ui.sessions._sidebar_helpers import session_archived, sidebar_row


def test_search_finds_an_archived_session_and_unarchives_it(
    request: pytest.FixtureRequest, live_server: str
) -> None:
    uniq = uuid.uuid4().hex[:6]
    project = f"E2E Search {uniq}"
    deploy = f"Deploy checklist {uniq}"
    deploy_in_project = f"Deploy rollback notes {uniq}"
    lunch = f"Lunch plans {uniq}"
    session_ids: list[str] = []
    try:
        session_ids.append(seed_archived_session(live_server, title=deploy, project=None))
        session_ids.append(
            seed_archived_session(live_server, title=deploy_in_project, project=project)
        )
        session_ids.append(seed_archived_session(live_server, title=lunch, project=None))
        page: Page = request.getfixturevalue("page")
        # A link to the search part, as Settings search sends, opens Archived focused on it.
        page.goto(f"{live_server}/settings/archived#archived-sessions:search")
        rows = page.get_by_test_id("archived-row")
        search = page.get_by_role("searchbox", name="Search archived sessions")
        expect(search).to_be_focused()
        for title in (deploy, deploy_in_project, lunch):
            expect(rows.filter(has_text=title)).to_have_count(1)

        search.fill(f"zebra {uniq}")
        expect(page.get_by_text(f"No archived sessions match “zebra {uniq}”.")).to_be_visible()
        expect(rows).to_have_count(0)

        # Clearing the box brings the whole list back.
        search.fill("")
        for title in (deploy, deploy_in_project, lunch):
            expect(rows.filter(has_text=title)).to_have_count(1)

        search.fill("Deploy")
        expect(rows.filter(has_text=deploy)).to_have_count(1)
        expect(rows.filter(has_text=deploy_in_project)).to_have_count(1)
        expect(rows.filter(has_text=lunch)).to_have_count(0)

        # The search narrows within the picked project too.
        page.get_by_test_id("archived-project-filter").click()
        page.get_by_test_id(f"archived-project-option-{project}").click()
        expect(rows.filter(has_text=deploy_in_project)).to_have_count(1)
        expect(rows).to_have_count(1)
        page.get_by_test_id("archived-project-filter").click()
        page.get_by_role("option", name="All projects", exact=True).click()

        search.fill(f"checklist {uniq}")
        match = rows.filter(has_text=deploy)
        expect(match).to_have_count(1)
        expect(rows).to_have_count(1)
        match.hover()
        match.get_by_test_id("unarchive-conversation").click()

        # Unarchiving opens the restored session, which is back in the sessions sidebar.
        expect(page).to_have_url(f"{live_server}/c/{session_ids[0]}")
        expect(sidebar_row(page, session_ids[0]).first).to_be_visible()
        assert not session_archived(live_server, session_ids[0])
    finally:
        delete_sessions(live_server, session_ids)
