"""E2E: spaces are tabs of the tabs sidebar when ``workspace_sidebar_v2`` and spaces are on.

A space's page is a static one, so no LLM or host runs.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT
from tests.e2e_ui.spaces.space_setup import (
    STORY,
    kept_page_space,
    parked_space_frames,
    published_space,
    show_in_session,
    shown_in,
    space_frame,
    space_with_session,
    story,
)

_UI_MS = 20_000
_DESKTOP = {"width": 1440, "height": 900}
# Set to a directory to save screenshots of each step, in light and dark.
_SHOTS = os.environ.get("SPACE_TABS_SIDEBAR_SHOTS")


@pytest.fixture(scope="module")
def tabs_spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A dedicated server with spaces and the tabs sidebar on; yields its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("tabs_spaces_server"),
        env={
            "OMNIGENT_FEATURES": "spaces,workspace_sidebar_v2",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def _shot(page: Page, name: str) -> None:
    if not _SHOTS:
        return
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.screenshot(path=os.path.join(_SHOTS, f"{name}-{scheme}.png"))
    page.emulate_media(color_scheme="light")


def _strip(page: Page):
    return page.get_by_role("toolbar", name="Workspace tabs")


def _space_tab(page: Page, name: str):
    return _strip(page).get_by_role("tab", name=name)


def test_a_space_is_a_tab_of_the_tabs_sidebar_and_fills_the_window(
    page: Page, tabs_spaces_server: str
) -> None:
    base = tabs_spaces_server
    name = f"Signups {secrets.token_hex(3)}"
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size(_DESKTOP)

    page.goto(f"{base}/c/{session_id}")
    # The tabs sidebar, not the classic one, holds the space.
    tab = _space_tab(page, name)
    expect(tab).to_be_visible(timeout=_UI_MS)
    expect(page.get_by_test_id("space-rail-tab")).to_have_count(0)
    tab.click()
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    _shot(page, "space-tab")

    # Full screen shows the space alone: its controls and Open session take the strip.
    _strip(page).get_by_role("button", name="Full screen").click()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(page.get_by_test_id("space-toolbar-slot")).to_be_visible(timeout=_UI_MS)
    expect(_space_tab(page, name)).to_have_count(0)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    _shot(page, "space-full-screen")

    # A reload of the link opens it full screen again.
    page.reload()
    expect(page.get_by_test_id("space-toolbar-slot")).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)

    # Open session gives the window back to the session, with the space's tab beside it.
    page.get_by_role("button", name="Open session").click()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(_space_tab(page, name)).to_be_visible(timeout=_UI_MS)

    # Closing the tab hides the space from this session only. The tab goes before the hide
    # request answers, so the server is read once it has.
    with page.expect_response(
        lambda response: (
            response.request.method == "PUT"
            and response.url.endswith(f"/{space_id}/sessions/{session_id}")
        ),
        timeout=_UI_MS,
    ) as hide:
        _strip(page).get_by_role("button", name=f"Close {name}").click()
    assert hide.value.ok
    expect(_space_tab(page, name)).to_have_count(0, timeout=_UI_MS)
    assert shown_in(base, session_id) == []


def test_a_link_to_a_sessions_second_space_keeps_that_space_full_screen(
    page: Page, tabs_spaces_server: str
) -> None:
    """A ``?space=`` link to the session's second space opens that one, not the first."""
    base = tabs_spaces_server
    first_name = f"Board {secrets.token_hex(3)}"
    second_name = f"Report {secrets.token_hex(3)}"
    _first_id, session_id = space_with_session(base, first_name)
    second_id = published_space(base, second_name)
    show_in_session(base, second_id, session_id)
    shown = shown_in(base, session_id)
    assert len(shown) == 2 and second_id in shown
    # The link names whichever of the two the session lists second.
    linked_id = shown[1]
    linked_name = second_name if linked_id == second_id else first_name
    page.set_viewport_size(_DESKTOP)

    page.goto(f"{base}/c/{session_id}?space={linked_id}")
    # Full screen shows the space alone, with its controls and Open session in the strip.
    expect(page.get_by_test_id("space-toolbar-slot")).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    # Once both space tabs have opened, the link's space is still the one shown.
    page.wait_for_timeout(1_000)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={linked_id}")
    expect(page.get_by_test_id("space-toolbar-slot")).to_be_visible()
    _shot(page, "second-space-link")

    # Open session shows both tabs, with the link's space selected.
    page.get_by_role("button", name="Open session").click()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(_space_tab(page, linked_name)).to_have_attribute(
        "aria-selected", "true", timeout=_UI_MS
    )


def test_a_new_space_starts_from_the_new_tab_page_and_cancel_closes_it(
    page: Page, tabs_spaces_server: str
) -> None:
    base = tabs_spaces_server
    name = f"Board {secrets.token_hex(3)}"
    _space_id, session_id = space_with_session(base, name)
    page.set_viewport_size(_DESKTOP)

    page.goto(f"{base}/c/{session_id}")
    expect(_space_tab(page, name)).to_be_visible(timeout=_UI_MS)
    _strip(page).get_by_role("button", name="New tab").click()
    page.get_by_role("option", name=re.compile(r"^Space\s*Build a small app")).click()

    draft = _space_tab(page, "New space")
    expect(draft).to_be_visible(timeout=_UI_MS)
    expect(draft).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("textbox", name="Describe the space")).to_be_visible(timeout=_UI_MS)
    _shot(page, "new-space-tab")

    # Cancel closes the draft's tab and its form.
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(draft).to_have_count(0, timeout=_UI_MS)
    expect(page.get_by_role("textbox", name="Describe the space")).to_have_count(0)


def test_a_space_tab_left_for_another_tab_comes_back_as_it_was(
    page: Page, tabs_spaces_server: str
) -> None:
    base = tabs_spaces_server
    name = f"Kept board {secrets.token_hex(3)}"
    space_id, session_id = kept_page_space(base, name)
    page.set_viewport_size(_DESKTOP)

    page.goto(f"{base}/c/{session_id}")
    tab = _space_tab(page, name)
    expect(tab).to_be_visible(timeout=_UI_MS)
    tab.click()
    loaded = space_frame(page).locator("#loaded")
    expect(loaded).not_to_be_empty(timeout=_UI_MS)
    first_load = loaded.inner_text()
    space_frame(page).get_by_label("Draft").fill("half written thought")

    # Another tab takes the sidebar: the space's frame leaves the screen, still loaded.
    _strip(page).get_by_role("button", name="New tab").click()
    expect(tab).to_have_attribute("aria-selected", "false", timeout=_UI_MS)
    expect(parked_space_frames(page)).to_have_count(1, timeout=_UI_MS)

    tab.click()
    expect(space_frame(page).get_by_label("Draft")).to_have_value(
        "half written thought", timeout=_UI_MS
    )
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
    expect(parked_space_frames(page)).to_have_count(0)

    # Another page takes the whole sidebar away, and the frame is kept the same way.
    page.get_by_test_id("spaces-nav").click()
    expect(page.get_by_test_id("spaces-list")).to_be_visible(timeout=_UI_MS)
    expect(parked_space_frames(page)).to_have_count(1, timeout=_UI_MS)

    # Back from the Spaces list, where it opens full screen: the same page, with the draft.
    page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
        has_text=name
    ).get_by_role("button", name=f"Open {name}").click()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(space_frame(page).get_by_label("Draft")).to_have_value(
        "half written thought", timeout=_UI_MS
    )
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
    expect(parked_space_frames(page)).to_have_count(0)
