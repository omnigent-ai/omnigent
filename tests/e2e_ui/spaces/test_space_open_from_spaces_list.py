"""E2E: opening a space from the Spaces list does not wait on the link it needs.

A space opened from the left Spaces menu goes to its viewer's space session. When that session's
side panel already lists the space, the session must open without waiting for the link answer, and
the space's content must come from the cache. On a first open, its content loads while the session
is being looked up instead of after the session page mounts. Runs with a 150 ms round trip, where
each serial request is visible in the timing. A space's page is static, so no LLM or host runs.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from playwright.sync_api import Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_UI_MS = 20_000
_ROUND_TRIP_MS = 150
_STORY = "Quarterly signups climbed sharply after the spring launch."
_PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Probe</title></head>'
    f'<body><h1>Probe</h1><p id="story">{_STORY}</p></body></html>'
)
# The page's location and whether the space's content is on screen, sampled on each poll.
_SAMPLE_JS = """() => {
  const frame = document.querySelector('iframe[title^="Space:"]');
  return [location.pathname, frame !== null];
}"""


def _session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def _published_space(base: str, name: str) -> str:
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
    return space_id


def _linked_space_session(base: str, space_id: str) -> str:
    """A session that shows the space in its side panel: the space's session."""
    session_id = _session(base)
    linked = httpx.put(
        f"{base}/v1/spaces/{space_id}/sessions/{session_id}",
        json={"linked": True},
        timeout=10.0,
    )
    linked.raise_for_status()
    return session_id


@dataclass
class _OpenTiming:
    """Milliseconds from the click, for the open's steps; None when it never happened."""

    navigated_ms: int | None
    content_on_screen_ms: int | None
    content_requested_ms: int | None
    link_answered_ms: int | None
    content_requests: int


def _route_path(url: str) -> str:
    return urlparse(url).path


def _open_from_list_timed(
    page: Page, space_id: str, session_id: str, click, timeout_s: float = 15.0
) -> _OpenTiming:
    """Runs `click` (which opens the space from its list) and times each step of the open."""
    started = time.perf_counter()

    def now_ms() -> int:
        return round((time.perf_counter() - started) * 1000)

    content_path = f"/v1/spaces/{space_id}/content"
    link_path = f"/v1/spaces/{space_id}/sessions/{session_id}"
    marks: dict[str, int | None] = {
        "content_requested": None,
        "link_answered": None,
        "navigated": None,
        "content_on_screen": None,
    }
    content_requests = 0

    def on_request(request) -> None:
        nonlocal content_requests
        if _route_path(request.url) == content_path:
            content_requests += 1
            marks["content_requested"] = marks["content_requested"] or now_ms()

    def on_finished(request) -> None:
        if request.method == "PUT" and _route_path(request.url) == link_path:
            marks["link_answered"] = now_ms()

    page.on("request", on_request)
    page.on("requestfinished", on_finished)
    try:
        click()
        story = (
            page.frame_locator("iframe[sandbox]")
            .frame_locator("iframe[sandbox]")
            .locator("#story")
        )
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            path, frame_shown = page.evaluate(_SAMPLE_JS)
            if path.startswith("/c/") and marks["navigated"] is None:
                marks["navigated"] = now_ms()
            if frame_shown and story.count() > 0:
                marks["content_on_screen"] = now_ms()
                break
            page.wait_for_timeout(10)
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("requestfinished", on_finished)
    return _OpenTiming(
        navigated_ms=marks["navigated"],
        content_on_screen_ms=marks["content_on_screen"],
        content_requested_ms=marks["content_requested"],
        link_answered_ms=marks["link_answered"],
        content_requests=content_requests,
    )


def _go_to_session(page: Page, path: str) -> None:
    """Moves to another view inside the app, the way the sidebar does, keeping the caches."""
    page.evaluate(
        "(target) => { history.pushState({}, '', target); "
        "dispatchEvent(new PopStateEvent('popstate', {state: {}})); }",
        path,
    )


def test_opening_from_spaces_after_another_view_does_not_wait_on_the_link(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Open from list {time.time_ns() % 1_000_000}"
    space_id = _published_space(base, name)
    session_id = _linked_space_session(base, space_id)
    other_session = _session(base)
    page.set_viewport_size({"width": 1280, "height": 800})
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    cdp.send(
        "Network.emulateNetworkConditions",
        {
            "offline": False,
            "latency": _ROUND_TRIP_MS,
            "downloadThroughput": -1,
            "uploadThroughput": -1,
        },
    )
    open_button = f"Open {name}"

    def open_from_list() -> None:
        page.get_by_test_id("spaces-nav").click()
        page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
            has_text=name
        ).get_by_role("button", name=open_button).click()

    # First open from the list: nothing is cached yet.
    page.goto(f"{spaces_server}/space", wait_until="load")
    first = _open_from_list_timed(page, space_id, session_id, open_from_list)
    expect(
        page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")
    ).to_have_text(_STORY, timeout=_UI_MS)
    # The content is requested while the session is looked up, before the session page opens.
    assert first.content_requested_ms is not None, "the space's content was never requested"
    assert first.navigated_ms is not None and first.content_requested_ms < first.navigated_ms, (
        f"content requested at {first.content_requested_ms} ms, after the session opened at "
        f"{first.navigated_ms} ms"
    )

    # Another view, then back to the space from the list: its session is cached and lists it.
    _go_to_session(page, f"/c/{other_session}")
    page.wait_for_timeout(800)
    again = _open_from_list_timed(page, space_id, session_id, open_from_list)
    assert again.navigated_ms is not None and again.content_on_screen_ms is not None
    # The session opens without waiting for the link: the link answers after the session opened.
    assert again.link_answered_ms is None or again.navigated_ms < again.link_answered_ms, (
        f"the session opened at {again.navigated_ms} ms, after the link answered at "
        f"{again.link_answered_ms} ms"
    )
    # The space's content is already cached for this session: it is not requested again.
    assert again.content_requests == 0
    cdp.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
    )
