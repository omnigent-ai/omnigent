"""Browser e2e for the pinned-row project hover flyout.

Pinning lifts a session out of its project folder into the flat "Pinned"
section (see ``test_sidebar_pin_unpin`` / ``test_sidebar_projects``), which
drops the visual cue for which project the session came from. To restore it,
hovering a pinned, project-owned row opens a flyout
(``data-testid="pinned-project-flyout"``) showing the session title plus a
folder icon and the project name (``ConversationRow`` / ``HoverCard`` in
Sidebar.tsx).

This drives the real chain the ``Sidebar`` unit tests mock out: the live
``PATCH /v1/sessions/{id}`` project move → the ``project_id`` membership on the
refreshed ``GET /v1/sessions`` list → the pinned peel keeping that membership →
the hover flyout resolving the project name (``project_id`` → name via the
project list, falling back to the legacy ``omni_project`` label). A browser
hover (which jsdom can't do) is what actually opens the Radix HoverCard here.
"""

from __future__ import annotations

import uuid

import httpx
from playwright.sync_api import Locator, Page, expect

from tests._helpers.sidebar import session_actions_panel


def _set_title(base_url: str, session_id: str, title: str) -> None:
    """Give a session a unique title via ``PATCH /v1/sessions/{id}`` so its row
    is easy to spot among other tests' sessions in the shared server."""
    resp = httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"title": title},
        timeout=10.0,
    )
    resp.raise_for_status()


def _section(page: Page, title: str) -> Locator:
    """Locate the sidebar ``<section>`` whose collapse-header button reads
    *title* (e.g. "Pinned" or a project name)."""
    return page.locator("section").filter(has=page.get_by_role("button", name=title, exact=True))


def _row(page: Page, session_id: str) -> Locator:
    """Locate the sidebar row (``<li>``) for *session_id* by its href."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def _create_project(page: Page, name: str) -> None:
    """Create an empty project via the "Projects" group header's "New project"
    (+) button, typing *name* into the dialog and confirming."""
    page.get_by_test_id("new-project").click()
    dialog_input = page.get_by_placeholder("Project name…")
    dialog_input.fill(name)
    page.get_by_test_id("new-project-confirm").click()


def _move_to_new_project(page: Page, row: Locator, name: str) -> None:
    """File *row*'s session into a fresh project *name*.

    Projects are created from the "Projects" group header's + button (the
    picker no longer offers an inline "Create new project"), so this first
    creates the empty project, then drives the row kebab → "Add to project" →
    picking that project from the list."""
    _create_project(page, name)
    row.hover()
    session_actions_panel(page).get_by_test_id("conversation-actions").click()
    page.get_by_test_id("move-to-project").click()
    page.get_by_role("menuitem", name="Projects", exact=True).hover()
    page.get_by_role("menuitem", name=name, exact=True).click()


def test_pinned_project_row_hover_shows_project_name(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Hovering a pinned, project-owned row surfaces its project name.

    Files the session into a fresh project, pins it (which lifts it into the
    flat "Pinned" section, away from the project folder), then hovers the
    pinned row and asserts the flyout shows the session title plus the project
    name. Catches a regression where the pinned peel drops the project label or
    the flyout stops resolving it.
    """
    base_url, session_id = seeded_session
    title = f"e2e-flyout-{uuid.uuid4().hex[:8]}"
    _set_title(base_url, session_id, title)
    project = f"Project {uuid.uuid4().hex[:6]}"

    page.goto(f"{base_url}/c/{session_id}")

    row = _row(page, session_id)
    expect(row).to_be_visible()

    # File it into a new project first, then pin it out of that folder.
    _move_to_new_project(page, row, project)
    expect(_section(page, project).locator(f'a[href="/c/{session_id}"]')).to_be_visible()

    project_row = (
        _section(page, project)
        .locator("li")
        .filter(has=page.locator(f'a[href="/c/{session_id}"]'))
    )
    project_row.hover()
    session_actions_panel(page).get_by_test_id("quick-pin-conversation").click()

    # Now under "Pinned" — the project folder no longer conveys its project.
    pinned_row = (
        _section(page, "Pinned")
        .locator("li")
        .filter(has=page.locator(f'a[href="/c/{session_id}"]'))
    )
    expect(pinned_row).to_be_visible()

    # Hovering the pinned row opens the project flyout with the folder icon +
    # project name and the session title.
    pinned_row.get_by_role("link").hover()
    flyout = page.get_by_test_id("pinned-project-flyout")
    expect(flyout).to_be_visible()
    expect(flyout).to_contain_text(project)
    expect(flyout).to_contain_text(title)
