"""Browser e2e: the sidebar's session filter survives a page reload.

Check the selected owner and the visible sessions after reloading. A saved
Others choice must also be reachable on a local frontend with sharing enabled.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from tests._helpers.browser import user_page
from tests.e2e_ui.collaboration._multi_user_server import (
    ADMIN_EMAIL,
    MultiUserServer,
    create_user_session,
    spawn_multi_user_server,
)
from tests.e2e_ui.sessions._sidebar_helpers import choose_session_filter, open_session_filters

# Edit access (2): enough to share a session with a non-owner. Mirrors
# LEVEL_EDIT in omnigent/server/auth.py.
_LEVEL_EDIT = 2

_FILTER = '[data-testid="session-filter"]'

# Where the sidebar persists the pick (see web/src/lib/sessionFilterPreferences.ts).
_STORAGE_KEY = "omnigent:sidebar-owner:v2"


def _create_session(server: MultiUserServer, *, owner_email: str, title: str) -> str:
    """Seed a titled session owned by the explicit header identity."""
    return create_user_session(
        server.base_url, headers={"X-Forwarded-Email": owner_email}, metadata={"title": title}
    )


def _grant(server: MultiUserServer, session_id: str, user_id: str, level: int) -> None:
    """Grant *user_id* *level* on *session_id* (the admin owner acts)."""
    resp = httpx.put(
        f"{server.base_url}/v1/sessions/{session_id}/permissions",
        json={"user_id": user_id, "level": level},
        headers={"X-Forwarded-Email": ADMIN_EMAIL},
        timeout=30.0,
    )
    resp.raise_for_status()


def _row(page: Page, session_id: str) -> Locator:
    """The sidebar row (``<li>``) for *session_id*, located by its href."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def _set_filter(page: Page, value: str) -> None:
    """Open the filter funnel and pick *value* (all/mine/shared/archived)."""
    choose_session_filter(page, value)


def _expect_checked_filter(page: Page, value: str) -> None:
    """Assert the selected owner, then close both menu levels."""
    open_session_filters(page)
    expect(page.get_by_test_id(f"session-owner-{value}")).to_have_attribute(
        "aria-checked", "true", timeout=15_000
    )
    # Close the menu so a follow-up assertion isn't blocked by Radix's
    # aria-hidden on the rest of the tree.
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")


@pytest.fixture(scope="module")
def multi_user_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[MultiUserServer]:
    """A NON-single-user server so the Shared filter renders."""
    server_tmp = tmp_path_factory.mktemp("e2e_ui_session_filter_persistence")
    yield from spawn_multi_user_server(mock_llm_server_url, server_tmp)


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_all_sessions_filter_survives_a_reload(
    browser: Browser,
    multi_user_server: MultiUserServer,
) -> None:
    """With the flag off, reloading an explicit All choice must still show shared sessions."""
    server = multi_user_server
    uniq = uuid.uuid4().hex[:6]
    viewer_email = f"viewer-filter-{uniq}@ui.test"

    owned = _create_session(server, owner_email=viewer_email, title=f"e2e-filter-owned-{uniq}")
    shared = _create_session(server, owner_email=ADMIN_EMAIL, title=f"e2e-filter-shared-{uniq}")
    _grant(server, shared, viewer_email, _LEVEL_EDIT)

    with user_page(browser, headers={"X-Forwarded-Email": viewer_email}) as page:
        page.goto(f"{server.public_url}/c/{owned}")
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)

        expect(_row(page, owned)).to_be_visible(timeout=30_000)
        expect(_row(page, shared)).to_have_count(0, timeout=30_000)

        _set_filter(page, "all")
        expect(_row(page, shared)).to_be_visible(timeout=15_000)
        expect(_row(page, owned)).to_be_visible()

        page.reload()
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)
        expect(_row(page, owned)).to_be_visible(timeout=30_000)
        expect(_row(page, shared)).to_be_visible(timeout=30_000)
        _expect_checked_filter(page, "all")


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_shared_sessions_filter_survives_a_reload(
    browser: Browser,
    multi_user_server: MultiUserServer,
) -> None:
    """An explicit Others choice survives reload and continues to hide owned sessions."""
    server = multi_user_server
    uniq = uuid.uuid4().hex[:6]
    viewer_email = f"viewer-shared-{uniq}@ui.test"

    owned = _create_session(server, owner_email=viewer_email, title=f"e2e-shared-owned-{uniq}")
    shared = _create_session(server, owner_email=ADMIN_EMAIL, title=f"e2e-shared-shared-{uniq}")
    _grant(server, shared, viewer_email, _LEVEL_EDIT)

    with user_page(browser, headers={"X-Forwarded-Email": viewer_email}) as page:
        page.goto(f"{server.public_url}/c/{owned}")
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)
        _set_filter(page, "shared")
        expect(_row(page, shared)).to_be_visible(timeout=15_000)
        expect(_row(page, owned)).to_have_count(0, timeout=15_000)

        page.reload()
        expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)
        expect(_row(page, shared)).to_be_visible(timeout=30_000)
        expect(_row(page, owned)).to_have_count(0)
        _expect_checked_filter(page, "shared")


@pytest.mark.flaky(reruns=2, reruns_delay=5)
def test_stored_shared_filter_remains_reachable_on_a_local_frontend(
    page: Page,
    live_server: str,
    seeded_session: tuple[str, str],
) -> None:
    """A local frontend keeps Others reachable and lets the viewer return to Mine."""
    _base_url, session_id = seeded_session
    page.add_init_script(f"localStorage.setItem({_STORAGE_KEY!r}, 'shared');")

    page.goto(f"{live_server}/c/{session_id}")
    expect(page.locator(_FILTER)).to_be_visible(timeout=30_000)

    expect(_row(page, session_id)).to_have_count(0)
    open_session_filters(page)
    expect(page.get_by_test_id("session-owner-shared")).to_have_attribute(
        "aria-checked", "true", timeout=15_000
    )
    page.get_by_test_id("session-owner-mine").click()
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    expect(_row(page, session_id)).to_be_visible(timeout=30_000)
