"""Shared setup for the spaces browser tests: a published space shown beside a session."""

from __future__ import annotations

from typing import Any

import httpx
from playwright.sync_api import FrameLocator, Locator, Page, Request, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

STORY = "Quarterly signups climbed sharply after the spring launch."
PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Probe</title></head>'
    f'<body><h1>Probe</h1><p id="story">{STORY}</p></body></html>'
)

_SESSIONS_ACCESS_PROMPT = "Let this space see your sessions?"
# The host's access prompts ignore answers for this long after they show
# (SPACE_PENDING_INPUT_ARM_DELAY_MS in web/src/spaces/host/SpacePendingInputPopover.tsx).
_ACCESS_PROMPT_ARM_MS = 250


def wait_until_sessions_access_prompt_arms(page: Page) -> None:
    """Wait until the sessions-access prompt shows and takes answers."""
    prompt = page.get_by_role("dialog", name=_SESSIONS_ACCESS_PROMPT)
    expect(prompt).to_be_visible(timeout=20_000)
    # The delay runs from the render that showed the prompt, which comes before it is seen.
    page.wait_for_timeout(_ACCESS_PROMPT_ARM_MS + 50)


def session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def published_space(
    base: str,
    name: str,
    *,
    html: str = PAGE_HTML,
    capabilities: list[str] | None = None,
    collections: dict[str, dict[str, object]] | None = None,
) -> str:
    """A published space with no session linked to it yet."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={
            "html": html,
            "sdk_version": 1,
            "capabilities": capabilities or [],
            "collections": collections or {},
        },
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    return space_id


def space_with_session(
    base: str,
    name: str,
    *,
    html: str = PAGE_HTML,
    capabilities: list[str] | None = None,
    collections: dict[str, dict[str, object]] | None = None,
) -> tuple[str, str]:
    """A published space, shown beside a new session, which is its space session."""
    space_id = published_space(
        base, name, html=html, capabilities=capabilities, collections=collections
    )
    session_id = session(base)
    show_in_session(base, space_id, session_id)
    return space_id, session_id


def show_in_session(base: str, space_id: str, session_id: str) -> None:
    """Shows a space beside a session."""
    httpx.put(
        f"{base}/v1/spaces/{space_id}/sessions/{session_id}",
        json={"linked": True},
        timeout=10.0,
    ).raise_for_status()


def shown_in(base: str, session_id: str) -> list[str]:
    """The ids of the spaces shown in a session's side panel."""
    resp = httpx.get(f"{base}/v1/spaces/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return [item["id"] for item in resp.json()["items"]]


def space_frame(page: Page) -> FrameLocator:
    """The document of the space on screen: the host document's frame holds it.

    A space the viewer left runs on in the parking element, which this leaves out.
    """
    return page.frame_locator(
        'iframe[sandbox]:not([data-testid="space-frame-parking"] iframe)'
    ).frame_locator("iframe[sandbox]")


def story(page: Page) -> Locator:
    """The space's own text, in the nested frames a space's page is drawn in."""
    return space_frame(page).locator("#story")


# A page that shows whether it was loaded again (a new number each load), holds a draft the
# viewer types, and watches a collection, so it polls the server while it shows.
KEPT_PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Kept</title></head>'
    f'<body><p id="story">{STORY}</p><p id="loaded"></p>'
    '<input id="draft" aria-label="Draft">'
    "<script>"
    'document.getElementById("loaded").textContent = String(Math.random());'
    "window.omnigent.connect().then(function (client) {"
    'client.data.collection("notes").watch(function () {}, { intervalMs: 1000 });'
    "});"
    "</script></body></html>"
)


# What ``KEPT_PAGE_HTML`` needs of its space to run its watch.
KEPT_PAGE_SPACE: dict[str, Any] = {
    "html": KEPT_PAGE_HTML,
    "capabilities": ["data.read", "data.write"],
    "collections": {"notes": {}},
}


def kept_page_space(base: str, name: str) -> tuple[str, str]:
    """A space running ``KEPT_PAGE_HTML``, shown beside a new session."""
    return space_with_session(base, name, **KEPT_PAGE_SPACE)


def is_watch_read(request: Request, space_id: str) -> bool:
    """Whether *request* is a read of one of the space page's watched collections."""
    return request.url.endswith(f"/{space_id}/rpc") and "data.v1.list" in (request.post_data or "")


def parked_space_frames(page: Page) -> Locator:
    """The frames of spaces the viewer left, kept running off screen."""
    return page.get_by_test_id("space-frame-parking").locator("iframe")
