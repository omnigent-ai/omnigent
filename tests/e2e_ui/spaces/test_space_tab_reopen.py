"""E2E: a session's space tab can be hidden and shown again, and a space opened from Spaces shows.

A full screen space also stays full screen when the window crosses the phone breakpoint, in
either direction, with its session's URL still naming it.

Hiding a space from a session's side panel (its ×) takes it off that session only. Opening the
space again from the Spaces list, the panel's "Open new" menu, the session's "Show space…" menu, or
a ``?space=`` link must show it in that session, not just open the session. Runs on a dedicated
server with the spaces feature on; a space's page is a static one, so no LLM or host runs.
"""

from __future__ import annotations

import os
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 800}
_PHONE = {"width": 1000, "height": 800}
# Set to a directory to save screenshots of each step.
_SHOTS = os.environ.get("SPACE_TAB_REOPEN_SHOTS")
_STORY = "Quarterly signups climbed sharply after the spring launch."
_PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Probe</title></head>'
    f'<body><h1>Probe</h1><p id="story">{_STORY}</p></body></html>'
)
_HIDE = "Hide from this session"


def _unique_name() -> str:
    """A space name no other test on this shared server uses, so its list row is found alone."""
    return f"Quarterly review {secrets.token_hex(3)}"


def _session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def _space_with_session(base: str, name: str) -> tuple[str, str]:
    """A published space, shown beside a new session, which is its space session."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={"html": _PAGE_HTML, "sdk_version": 1, "capabilities": [], "collections": {}},
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    session_id = _session(base)
    linked = httpx.put(
        f"{base}/v1/spaces/{space_id}/sessions/{session_id}",
        json={"linked": True},
        timeout=10.0,
    )
    linked.raise_for_status()
    return space_id, session_id


def _shown_in(base: str, session_id: str) -> list[str]:
    resp = httpx.get(f"{base}/v1/spaces/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return [item["id"] for item in resp.json()["items"]]


def _tab(page: Page, name: str):
    return page.locator('[data-testid="space-rail-tab"]').filter(has_text=name)


def _story(page: Page):
    """The space's own text, in the nested frames a space's page is drawn in."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")


def _hide(page: Page, name: str) -> None:
    """Hides the named space's tab from this session with its × button, the tab's last button."""
    tab = _tab(page, name)
    expect(tab).to_be_visible(timeout=_UI_MS)
    tab.locator("button").last.click()
    expect(tab).to_have_count(0, timeout=_UI_MS)


def _shot(page: Page, name: str) -> None:
    if _SHOTS:
        page.screenshot(path=os.path.join(_SHOTS, f"{name}.png"))


def test_a_hidden_space_opened_from_spaces_shows_full_screen_in_its_session(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = _space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)
    # Hiding takes the space off this session only: the server keeps it as hidden, not gone.
    assert _shown_in(base, session_id) == []

    # Spaces in the left navigation, then the space: the session opens with the space full screen.
    page.get_by_test_id("spaces-nav").click()
    page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
        has_text=name
    ).get_by_role("button", name=f"Open {name}").click()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    _shot(page, "reopen_from_spaces_full_screen")
    assert _shown_in(base, session_id) == [space_id]


def test_a_hidden_space_comes_back_from_the_open_new_menu(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = _space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)

    # The "+" menu lists the spaces this session can show, the hidden one marked as hidden.
    page.get_by_role("button", name="Open new").click()
    item = page.get_by_role("menuitem").filter(has_text=name)
    expect(item).to_contain_text("Hidden", timeout=_UI_MS)
    _shot(page, "open_new_menu_lists_hidden_space")
    item.click()

    expect(_tab(page, name)).to_be_visible(timeout=_UI_MS)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    assert _shown_in(base, session_id) == [space_id]


def test_a_hidden_space_comes_back_from_the_session_menu(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = _space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)

    page.get_by_role("banner").get_by_role("button", name="Conversation actions").click()
    page.get_by_role("menuitem", name="Show space…").click()
    page.get_by_role("menuitem").filter(has_text=name).click()

    expect(_tab(page, name)).to_be_visible(timeout=_UI_MS)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    assert _shown_in(base, session_id) == [space_id]


def test_a_space_link_to_a_hidden_space_shows_it_again(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = _space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)
    assert _shown_in(base, session_id) == []

    # Reloading or opening the page's link names the space, which the session shows again.
    page.goto(f"{base}/c/{session_id}?space={space_id}")
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    assert _shown_in(base, session_id) == [space_id]


def _workspace_toolbar_open_sidebar(page: Page):
    """The panel's "Open sidebar" button, shown while a desktop full screen hides the sidebar."""
    return page.get_by_role("toolbar", name="Workspace tabs").get_by_label("Open sidebar")


def _url_space(page: Page) -> str | None:
    """The space the URL names as full screen, or None."""
    values = parse_qs(urlsplit(page.url).query).get("space")
    return values[0] if values else None


def test_a_full_screen_space_survives_narrowing_and_widening_the_window(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id, session_id = _space_with_session(base, "Breakpoint desktop first")
    page.set_viewport_size(_DESKTOP)
    page.goto(f"{base}/c/{session_id}?space={space_id}")
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)

    # Narrowing past the breakpoint: the space covers the session as the phone's sheet.
    page.set_viewport_size(_PHONE)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    assert _url_space(page) == space_id

    # Widening back: the space is full screen on the desktop again, and the URL still names it.
    page.set_viewport_size(_DESKTOP)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(_workspace_toolbar_open_sidebar(page)).to_be_visible(timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    assert _url_space(page) == space_id


def test_a_phone_sheet_space_stays_full_screen_when_widened_and_narrowed_again(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id, session_id = _space_with_session(base, "Breakpoint phone first")
    page.set_viewport_size(_PHONE)
    page.goto(f"{base}/c/{session_id}?space={space_id}")
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)

    # Widening: the sheet's space becomes the desktop's full screen space.
    page.set_viewport_size(_DESKTOP)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(_workspace_toolbar_open_sidebar(page)).to_be_visible(timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    assert _url_space(page) == space_id

    # Narrowing again: the space is the phone's sheet once more, still named by the URL.
    page.set_viewport_size(_PHONE)
    expect(_story(page)).to_have_text(_STORY, timeout=_UI_MS)
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    assert _url_space(page) == space_id
