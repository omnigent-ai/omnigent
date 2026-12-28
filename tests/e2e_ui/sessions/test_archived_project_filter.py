"""Browser e2e for the Archived settings view's project filter.

Settings → Archived (``/settings/archived``) lists archived sessions and —
when an archived session has a project id — offers a **Project**
picker that narrows the list server-side (``GET /v1/sessions?project=``).
The picker's option set comes from a dedicated archived-only scan
(``useArchivedProjectNames``), so a project whose sessions are *all*
archived still appears alongside the first-class project list.

These drive the real chain the ``SettingsPage`` unit tests mock out: seed
archived sessions across projects over the REST API, load the view, and
assert the picker options, the server-filtered list, the "All projects"
reset, and the ``Load more`` pager against the live server. All seeded
titles and project names carry a uuid suffix so the assertions are immune
to other tests' sessions on the shared server.
"""

from __future__ import annotations

import uuid

from playwright.sync_api import Page, expect

from tests.e2e_ui.sessions._archived_sessions import (
    delete_sessions as _delete_sessions,
)
from tests.e2e_ui.sessions._archived_sessions import (
    seed_archived_session as _seed_archived_session,
)

_PAGE_SIZE = 30


def _pick_project(page: Page, option_name: str) -> None:
    """Open the Project picker and select an option.

    :param option_name: A project name (matched via its
        ``archived-project-option-<name>`` testid) or the literal
        ``"All projects"`` reset option (matched by role, since the reset
        item carries no per-project testid).
    """
    page.get_by_test_id("archived-project-filter").click()
    if option_name == "All projects":
        option = page.get_by_role("option", name="All projects", exact=True)
    else:
        option = page.get_by_test_id(f"archived-project-option-{option_name}")
    expect(option).to_be_visible()
    option.click()


def test_archived_project_filter_narrows_and_resets(
    page: Page,
    live_server: str,
) -> None:
    """Picking a project narrows the archived list; "All projects" restores it.

    Seeds two projects whose sessions are all archived (two rows in one, one
    in the other), then asserts:

    - both projects appear as picker options (the archived-only scan finds
      them even when every member is archived);
    - selecting a project shows exactly its rows and hides the other's;
    - switching projects re-filters;
    - "All projects" restores the full list.
    """
    uniq = uuid.uuid4().hex[:6]
    proj_a = f"E2E Alpha {uniq}"
    proj_b = f"E2E Beta {uniq}"
    titles = {
        "a1": f"e2e-archfilter-a1-{uniq}",
        "a2": f"e2e-archfilter-a2-{uniq}",
        "b1": f"e2e-archfilter-b1-{uniq}",
    }
    session_ids: list[str] = []
    try:
        session_ids.append(_seed_archived_session(live_server, title=titles["a1"], project=proj_a))
        session_ids.append(_seed_archived_session(live_server, title=titles["a2"], project=proj_a))
        session_ids.append(_seed_archived_session(live_server, title=titles["b1"], project=proj_b))

        page.goto(f"{live_server}/settings/archived")
        rows = page.get_by_test_id("archived-row")

        # Unfiltered: all three rows are present (newest by updated_at, so
        # they sort onto the first page even on a shared server).
        for title in titles.values():
            expect(rows.filter(has_text=title)).to_have_count(1)

        # Both all-archived projects are offered as options.
        page.get_by_test_id("archived-project-filter").click()
        expect(page.get_by_test_id(f"archived-project-option-{proj_a}")).to_be_visible()
        expect(page.get_by_test_id(f"archived-project-option-{proj_b}")).to_be_visible()
        page.get_by_test_id(f"archived-project-option-{proj_a}").click()

        # Filtered to A: exactly A's rows; B's row is gone.
        expect(rows.filter(has_text=titles["a1"])).to_have_count(1)
        expect(rows.filter(has_text=titles["a2"])).to_have_count(1)
        expect(rows.filter(has_text=titles["b1"])).to_have_count(0)
        expect(rows).to_have_count(2)

        # Switch to B: re-filters rather than accumulating.
        _pick_project(page, proj_b)
        expect(rows.filter(has_text=titles["b1"])).to_have_count(1)
        expect(rows.filter(has_text=titles["a1"])).to_have_count(0)
        expect(rows).to_have_count(1)

        # Reset restores the unfiltered list.
        _pick_project(page, "All projects")
        for title in titles.values():
            expect(rows.filter(has_text=title)).to_have_count(1)
    finally:
        _delete_sessions(live_server, session_ids)


def test_archived_project_filter_load_more_pages_through(
    page: Page,
    live_server: str,
) -> None:
    """ "Load more" pages a project-filtered archived list past the page size.

    Seeds one page worth of archived sessions plus two extra in a single
    project, filters to it (scoping the server query to just these rows, so
    the pagination is deterministic on a shared server), and asserts the
    first page renders with a visible ``Load more`` that fetches the rest
    and then disappears.
    """
    uniq = uuid.uuid4().hex[:6]
    project = f"E2E Paged {uniq}"
    total = _PAGE_SIZE + 2
    session_ids: list[str] = []
    try:
        for i in range(total):
            session_ids.append(
                _seed_archived_session(
                    live_server,
                    title=f"e2e-archpage-{i:02d}-{uniq}",
                    project=project,
                )
            )

        page.goto(f"{live_server}/settings/archived")
        _pick_project(page, project)

        rows = page.get_by_test_id("archived-row")
        expect(rows).to_have_count(_PAGE_SIZE)
        load_more = page.get_by_test_id("archived-load-more")
        expect(load_more).to_be_visible()

        load_more.click()
        expect(rows).to_have_count(total)
        expect(load_more).to_have_count(0)
    finally:
        _delete_sessions(live_server, session_ids)
