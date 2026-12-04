"""E2E: opening a space from the Spaces list does not wait on the link it needs.

A space opened from the left Spaces menu goes to its viewer's space session. When that session's
side panel already lists the space, the session opens without waiting for the link, and the
space's content comes from the cache. On a first open, the content loads while the session is
looked up instead of after the session page mounts. Runs with a 150 ms round trip, where each
serial request is visible in the timing. A space's page is static, so no LLM or host runs.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import STORY, session, space_with_session, story

_UI_MS = 20_000
_ROUND_TRIP_MS = 150
# How long a link may take to answer once the space shows, before it counts as never answered.
_LINK_ANSWER_MS = 5_000
# The page's location and whether a space frame is on screen, sampled on each poll.
_SAMPLE_JS = (
    """() => [location.pathname, document.querySelector('iframe[title^="Space:"]') !== null]"""
)


@dataclass
class _OpenTiming:
    """Milliseconds from the click to each step of an open; None when the step never happened."""

    navigated_ms: int | None
    content_on_screen_ms: int | None
    content_requested_ms: int | None
    content_requests: int
    link_started_ms: int | None
    link_answered_ms: int | None
    link_status: int | None
    navigated_path: str | None


def _path(url: str) -> str:
    return urlparse(url).path


def _open_from_list_timed(
    page: Page, space_id: str, session_id: str, open_space: Callable[[], None]
) -> _OpenTiming:
    """Runs `open_space` (which opens the space from its list) and times each step of the open."""
    started = time.perf_counter()

    def now_ms() -> int:
        return round((time.perf_counter() - started) * 1000)

    content_path = f"/v1/spaces/{space_id}/content"
    link_path = f"/v1/spaces/{space_id}/sessions/{session_id}"
    marks: dict[str, int | None] = {
        "navigated": None,
        "content_requested": None,
        "content_on_screen": None,
        "link_started": None,
        "link_answered": None,
        "link_status": None,
        "navigated_path": None,
    }
    content_requests = 0

    def on_request(request) -> None:
        nonlocal content_requests
        if _path(request.url) == content_path:
            content_requests += 1
            marks["content_requested"] = marks["content_requested"] or now_ms()
        if request.method == "PUT" and _path(request.url) == link_path:
            marks["link_started"] = marks["link_started"] or now_ms()

    def on_finished(request) -> None:
        if request.method == "PUT" and _path(request.url) == link_path:
            marks["link_answered"] = marks["link_answered"] or now_ms()

    def on_response(response) -> None:
        if response.request.method == "PUT" and _path(response.url) == link_path:
            marks["link_status"] = response.status

    page.on("request", on_request)
    page.on("requestfinished", on_finished)
    page.on("response", on_response)
    try:
        open_space()
        shown = story(page)
        deadline = time.perf_counter() + _UI_MS / 1000
        while time.perf_counter() < deadline:
            path, frame_shown = page.evaluate(_SAMPLE_JS)
            if path.startswith("/c/") and marks["navigated"] is None:
                marks["navigated"] = now_ms()
                marks["navigated_path"] = path
            if frame_shown and shown.count() > 0:
                marks["content_on_screen"] = now_ms()
                break
            page.wait_for_timeout(10)
        # The link may answer after the space shows; wait for it so its timing is known.
        link_deadline = time.perf_counter() + _LINK_ANSWER_MS / 1000
        while marks["link_started"] is not None and marks["link_answered"] is None:
            if time.perf_counter() > link_deadline:
                break
            page.wait_for_timeout(10)
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("requestfinished", on_finished)
        page.remove_listener("response", on_response)
    return _OpenTiming(
        navigated_ms=marks["navigated"],
        content_on_screen_ms=marks["content_on_screen"],
        content_requested_ms=marks["content_requested"],
        content_requests=content_requests,
        link_started_ms=marks["link_started"],
        link_answered_ms=marks["link_answered"],
        link_status=marks["link_status"],
        navigated_path=marks["navigated_path"],
    )


def _go_to_session(page: Page, path: str) -> None:
    """Moves to another view inside the app, the way the sidebar does, keeping the caches."""
    page.evaluate(
        "(target) => { history.pushState({}, '', target); "
        "dispatchEvent(new PopStateEvent('popstate', {state: {}})); }",
        path,
    )


def _set_round_trip(page: Page, latency_ms: int):
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    cdp.send(
        "Network.emulateNetworkConditions",
        {
            "offline": False,
            "latency": latency_ms,
            "downloadThroughput": -1,
            "uploadThroughput": -1,
        },
    )
    return cdp


def _open_from_spaces_list(page: Page, name: str) -> None:
    page.get_by_test_id("spaces-nav").click()
    page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
        has_text=name
    ).get_by_role("button", name=f"Open {name}").click()


def test_opening_from_spaces_after_another_view_does_not_wait_on_the_link(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Open from list {time.time_ns() % 1_000_000}"
    space_id, session_a = space_with_session(base, name)
    session_b = session(base)
    page.set_viewport_size({"width": 1280, "height": 800})
    cdp = _set_round_trip(page, _ROUND_TRIP_MS)

    def open_from_list() -> None:
        _open_from_spaces_list(page, name)

    # First open from the list: nothing is cached yet, so the content is requested while the
    # session is looked up, before the session page opens.
    page.goto(f"{base}/space", wait_until="load")
    first = _open_from_list_timed(page, space_id, session_a, open_from_list)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert first.content_requests == 1, f"content requested {first.content_requests} times"
    assert first.content_requested_ms is not None and first.navigated_ms is not None
    assert first.content_requested_ms < first.navigated_ms, (
        f"content requested at {first.content_requested_ms} ms, after the session opened at "
        f"{first.navigated_ms} ms"
    )

    # Another view, then back to the space from the list: its session's panel is cached and lists
    # it, so the session opens without waiting for the link, which still goes out.
    _go_to_session(page, f"/c/{session_b}")
    again = _open_from_list_timed(page, space_id, session_a, open_from_list)
    assert again.navigated_path == f"/c/{session_a}", f"opened {again.navigated_path}"
    assert again.content_on_screen_ms is not None
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert again.link_started_ms is not None, "the link to the session was never sent"
    assert again.link_answered_ms is not None, "the link to the session never answered"
    assert again.link_status == 200, f"the link answered with {again.link_status}"
    assert again.navigated_ms < again.link_answered_ms, (
        f"the session opened at {again.navigated_ms} ms, after the link answered at "
        f"{again.link_answered_ms} ms"
    )
    assert again.content_requests == 0, "the cached content was requested again"
    cdp.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
    )
