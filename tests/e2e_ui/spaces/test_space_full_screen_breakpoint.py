"""E2E: a full screen space stays full screen when the window crosses the phone breakpoint.

Narrowing the window below the desktop layout's breakpoint turns the space into the phone's sheet,
and widening it turns the sheet back into a full screen panel. Either way the space stays full
screen and the session's URL keeps naming it, so reloading or sharing that URL reopens it the same
way. Runs on a dedicated server with the spaces feature on; the space's page is a static one, so no
LLM or host runs.
"""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 800}
_PHONE = {"width": 1000, "height": 800}
_STORY = "Quarterly signups climbed sharply after the spring launch."
_PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Probe</title></head>'
    f'<body><h1>Probe</h1><p id="story">{_STORY}</p></body></html>'
)


def _session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def _space_with_session(base: str, name: str) -> tuple[str, str]:
    """A published space linked to a new session, so the session's side panel shows it."""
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


def _story(page: Page):
    """The space's own text, in the nested frames a space's page is drawn in."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")


def _workspace_toolbar_open_sidebar(page: Page):
    """The panel's "Open sidebar" button, shown while a desktop full screen hides the sidebar."""
    return page.get_by_role("toolbar", name="Workspace tabs").get_by_label("Open sidebar")


def _url_space(page: Page) -> str | None:
    """The space the URL names as full screen, or None."""
    from urllib.parse import parse_qs, urlsplit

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
