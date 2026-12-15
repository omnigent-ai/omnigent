"""Browser E2E for pinned visibility and project membership across sidebar filters.

Pins stay visible on every filter. Project folders keep live owned members on
All / My, switch to archived owned members on Archived, and hide on Shared. These
journeys use the real REST API and a dedicated multi-user server so the Shared
filter and owner boundaries are exercised.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from tests._helpers.browser import user_page
from tests._helpers.sidebar import session_actions_panel
from tests.e2e_ui.collaboration._multi_user_server import (
    ADMIN_EMAIL,
    MultiUserServer,
    create_user_session,
    spawn_multi_user_server,
)
from tests.e2e_ui.sessions._sidebar_helpers import choose_session_filter

# Edit access (2): enough to share a session with a non-owner. Mirrors
# LEVEL_EDIT in omnigent/server/auth.py.
_LEVEL_EDIT = 2

# Reserved label key storing project membership (see ``list_projects`` /
# ``web/src/lib/sessionListCache.ts``). Filing via the label exercises the
# dual-read the sidebar's Projects group relies on.
_PROJECT_LABEL_KEY = "omni_project"

_FILTER = '[data-testid="session-filter"]'


@pytest.fixture(scope="module")
def multi_user_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[MultiUserServer]:
    """A NON-single-user server so the Shared filter renders."""
    server_tmp = tmp_path_factory.mktemp("e2e_ui_sidebar_filter_independence")
    yield from spawn_multi_user_server(mock_llm_server_url, server_tmp)


def _create_session(server: MultiUserServer, *, owner_email: str, title: str) -> str:
    """Seed a titled session owned by the explicit header identity."""
    return create_user_session(
        server.base_url, headers={"X-Forwarded-Email": owner_email}, metadata={"title": title}
    )


def _patch(server: MultiUserServer, session_id: str, actor_email: str, body: dict) -> None:
    """PATCH a session as *actor_email* (title / labels / archived)."""
    resp = httpx.patch(
        f"{server.base_url}/v1/sessions/{session_id}",
        json=body,
        headers={"X-Forwarded-Email": actor_email},
        timeout=10.0,
    )
    resp.raise_for_status()


def _grant(server: MultiUserServer, session_id: str, user_id: str, level: int) -> None:
    """Grant *user_id* *level* on *session_id* (the admin owner acts)."""
    resp = httpx.put(
        f"{server.base_url}/v1/sessions/{session_id}/permissions",
        json={"user_id": user_id, "level": level},
        headers={"X-Forwarded-Email": ADMIN_EMAIL},
        timeout=30.0,
    )
    resp.raise_for_status()


def _section(page: Page, title: str) -> Locator:
    """The sidebar ``<section>`` whose collapse-header button reads *title*."""
    return page.locator("section").filter(has=page.get_by_role("button", name=title, exact=True))


def _row(page: Page, session_id: str) -> Locator:
    """The sidebar row (``<li>``) for *session_id*, located by its href."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def _set_filter(page: Page, value: str) -> None:
    """Open the filter funnel and pick *value* (all/mine/shared/archived)."""
    choose_session_filter(page, value)
    # Reopening before the closing menu returns focus to its trigger closes it again.
    expect(page.get_by_role("menu")).to_have_count(0)


def _pin_row(page: Page, session_id: str) -> None:
    """Pin *session_id* via its hover-revealed quick-pin quick action."""
    row = _row(page, session_id)
    expect(row).to_be_visible(timeout=30_000)
    row.hover()
    pin_button = session_actions_panel(page).get_by_test_id("quick-pin-conversation")
    expect(pin_button).to_have_attribute("aria-label", "Pin conversation")
    pin_button.click()
    # The toggle flips to unpin once the pin lands — prove it went through the
    # sidebar's pin state, not a local no-op. Pinning moves the row under the
    # Pinned section, so wait for it there and hover that row before reading
    # the flipped label.
    pinned_row = _section(page, "Pinned").locator(f'a[href="/c/{session_id}"]')
    expect(pinned_row).to_be_visible(timeout=30_000)
    pinned_row.hover()
    expect(session_actions_panel(page).get_by_test_id("quick-pin-conversation")).to_have_attribute(
        "aria-label", "Unpin conversation", timeout=15_000
    )


def _pinned_has(page: Page, session_id: str) -> None:
    """Assert *session_id* is present under the Pinned section header."""
    expect(_section(page, "Pinned").locator(f'a[href="/c/{session_id}"]')).to_be_visible(
        timeout=30_000
    )


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_pinned_section_ignores_the_session_filter(
    browser: Browser,
    multi_user_server: MultiUserServer,
) -> None:
    """Every pin stays under Pinned on My / Shared / Archived filters.

    Pins the viewer's OWN session and a session SHARED with them, then walks the
    filter through My sessions, Shared sessions, and Archived sessions — both
    pins must stay under Pinned on all three. Before the fix the Pinned section
    was built from the filtered slice, so the shared pin vanished on "My
    sessions" and the owned pin vanished on "Shared with me".
    """
    server = multi_user_server
    uniq = uuid.uuid4().hex[:6]
    viewer_email = f"viewer-pin-{uniq}@ui.test"

    # A session the viewer OWNS, and a session the admin owns SHARED with the
    # viewer (so "All sessions" shows both up front, ready to pin).
    owned = _create_session(server, owner_email=viewer_email, title=f"e2e-pin-owned-{uniq}")
    shared = _create_session(server, owner_email=ADMIN_EMAIL, title=f"e2e-pin-shared-{uniq}")
    _grant(server, shared, viewer_email, _LEVEL_EDIT)

    with user_page(browser, headers={"X-Forwarded-Email": viewer_email}) as page:
        page.goto(f"{server.public_url}/c/{owned}")
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)

        # Switch to "All sessions" so both rows show, then pin both. (The
        # default "My sessions" hides the shared row, leaving nothing to pin.)
        _set_filter(page, "all")
        _pin_row(page, owned)
        _pin_row(page, shared)
        _pinned_has(page, owned)
        _pinned_has(page, shared)

        # My sessions: the owned pin is expected, and the SHARED pin must not
        # drop out even though it isn't owned by the viewer.
        _set_filter(page, "mine")
        _pinned_has(page, owned)
        _pinned_has(page, shared)

        # Shared sessions: the shared pin is expected, and the OWNED pin must
        # not drop out even though the viewer owns it.
        _set_filter(page, "shared")
        _pinned_has(page, owned)
        _pinned_has(page, shared)

        # Archived sessions: neither pin is archived, but switching here must
        # not empty the Pinned section either.
        _set_filter(page, "archived")
        _pinned_has(page, owned)
        _pinned_has(page, shared)


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_project_folders_follow_archived_filter(
    browser: Browser,
    multi_user_server: MultiUserServer,
) -> None:
    """Folders hide on Shared and switch between live and archived members."""
    server = multi_user_server
    uniq = uuid.uuid4().hex[:6]
    viewer_email = f"viewer-proj-{uniq}@ui.test"
    project = f"E2E Proj {uniq}"

    # A viewer-owned session filed into a project (filing is owner-only, so the
    # folder surfaces for the owner). Pin nothing here — pin-precedence would
    # float it out of the folder.
    filed = _create_session(server, owner_email=viewer_email, title=f"e2e-proj-filed-{uniq}")
    _patch(server, filed, viewer_email, {"labels": {_PROJECT_LABEL_KEY: project}})

    archived = _create_session(server, owner_email=viewer_email, title=f"e2e-proj-archived-{uniq}")
    _patch(
        server, archived, viewer_email, {"labels": {_PROJECT_LABEL_KEY: project}, "archived": True}
    )
    unfiled = _create_session(server, owner_email=viewer_email, title=f"e2e-unfiled-{uniq}")
    _patch(server, unfiled, viewer_email, {"archived": True})

    with user_page(browser, headers={"X-Forwarded-Email": viewer_email}) as page:
        page.goto(f"{server.public_url}/c/{filed}")
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)

        # My sessions: the Projects group and the project folder render.
        _set_filter(page, "mine")
        expect(page.get_by_role("button", name="Projects", exact=True)).to_be_visible(
            timeout=30_000
        )
        expect(page.get_by_role("button", name=project, exact=True)).to_be_visible()

        project_button = page.get_by_role("button", name=project, exact=True)
        if project_button.get_attribute("aria-expanded") != "true":
            project_button.locator("[data-section-toggle]").first.click()
        expect(project_button).to_have_attribute("aria-expanded", "true")
        folder = page.get_by_role("button", name=project, exact=True).locator(
            "xpath=ancestor::section[1]"
        )
        expect(folder.locator(f'a[href="/c/{filed}"]')).to_be_visible()
        expect(folder.locator(f'a[href="/c/{archived}"]')).to_have_count(0)

        # Others hides owned folders while keeping the Projects list available.
        _set_filter(page, "shared")
        expect(page.get_by_role("button", name="Projects", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name=project, exact=True)).to_have_count(0)

        # Archived members are filed in the folder, leaving only unfiled archives flat.
        _set_filter(page, "mine")
        _set_filter(page, "archived")
        expect(folder.locator(f'a[href="/c/{archived}"]')).to_be_visible()
        expect(folder.locator(f'a[href="/c/{filed}"]')).to_have_count(0)
        sessions = _section(page, "Sessions")
        expect(sessions.locator(f'a[href="/c/{unfiled}"]')).to_be_visible()
        expect(sessions.locator(f'a[href="/c/{archived}"]')).to_have_count(0)

        _set_filter(page, "mine")
        expect(folder.locator(f'a[href="/c/{filed}"]')).to_be_visible()
        expect(folder.locator(f'a[href="/c/{archived}"]')).to_have_count(0)


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_shared_session_stays_in_shared_section_on_project_name_collision(
    browser: Browser,
    multi_user_server: MultiUserServer,
) -> None:
    """A shared session with a colliding project label isn't pulled into a folder.

    Filing is owner-only (unlike pins), so project-folder membership is
    ownership-gated. The viewer owns a session filed under a project, and a
    DIFFERENT owner's session — shared with the viewer — carries the same
    project-name label. That collision must not pull the foreign session into
    the viewer's folder (which would also drop it from "Shared with me").
    """
    server = multi_user_server
    uniq = uuid.uuid4().hex[:6]
    viewer_email = f"viewer-collide-{uniq}@ui.test"
    project = f"E2E Collide {uniq}"

    # The viewer's own session filed under the project (surfaces the folder).
    owned = _create_session(server, owner_email=viewer_email, title=f"e2e-collide-owned-{uniq}")
    _patch(server, owned, viewer_email, {"labels": {_PROJECT_LABEL_KEY: project}})
    # An admin-owned session SHARED with the viewer, carrying the SAME project
    # label — the name collision the ownership guard must reject.
    shared = _create_session(server, owner_email=ADMIN_EMAIL, title=f"e2e-collide-shared-{uniq}")
    _patch(server, shared, ADMIN_EMAIL, {"labels": {_PROJECT_LABEL_KEY: project}})
    _grant(server, shared, viewer_email, _LEVEL_EDIT)

    with user_page(browser, headers={"X-Forwarded-Email": viewer_email}) as page:
        page.goto(f"{server.public_url}/c/{owned}")
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)
        # The shared row is hidden under the default "My sessions"; switch to
        # "All sessions", since this test is about where that shared row lands.
        _set_filter(page, "all")

        # The folder exists (the owned session filed it), but the shared session
        # is NOT filed away: it stays in "Shared with me", not the folder.
        expect(page.get_by_role("button", name=project, exact=True)).to_be_visible(timeout=30_000)
        expect(_section(page, "Shared with me").locator(f'a[href="/c/{shared}"]')).to_be_visible()
        expect(_row(page, shared)).to_be_visible()
