"""E2E: a space opened from the Spaces list loads its content while its session is looked up.

On a first open, the space's published content is requested before the session page opens, so
the session's frame finds it cached. A reopen after another view reuses that content without
requesting it again, and goes to the session it opened the space beside before asking the
server. Runs with a 150 ms round trip, where each serial request is visible in the timing. A
space's page is static, so no LLM or host runs.

When the server names another session for the space, the viewer is moved there, unless they
have already gone elsewhere.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from playwright.sync_api import Page, Route, expect

from tests.e2e_ui.spaces.space_setup import (
    STORY,
    session,
    show_in_session,
    space_with_session,
    story,
)

_UI_MS = 20_000
_ROUND_TRIP_MS = 150
# How long a link may take to answer once the space shows, before it counts as never answered.
_LINK_ANSWER_MS = 5_000
# The page's location and whether a space frame is on screen, sampled on each poll. A frame kept
# off screen for a space the viewer left is in the page too, and is not on screen.
_SAMPLE_JS = """() => [
  location.pathname,
  [...document.querySelectorAll('iframe[title^="Space:"]')].some(
    (frame) => frame.closest('[data-testid="space-frame-parking"]') === null,
  ),
]"""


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

    # Another view, then back to the space from the list. Its content is already cached, and
    # the first open left its session known, still showing the space. The server's answer to
    # "which session is the space's" is held, to see what the page does without it.
    _go_to_session(page, f"/c/{session_b}")
    lookup_path = f"/v1/spaces/{space_id}/session"
    link_path = f"/v1/spaces/{space_id}/sessions/{session_a}"
    held: list[Route] = []
    sent: list[str] = []

    def is_lookup(url: str) -> bool:
        return _path(url) == lookup_path

    def hold(route: Route) -> None:
        held.append(route)

    page.route(is_lookup, hold)
    page.on("request", lambda request: sent.append(f"{request.method} {_path(request.url)}"))
    with page.expect_request(lambda request: is_lookup(request.url), timeout=_UI_MS):
        open_from_list()

    # The page is on the session with the space on screen while the lookup is unanswered, and
    # nothing was linked or loaded again for it.
    expect(page).to_have_url(re.compile(rf"/c/{session_a}(\?|$)"), timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert len(held) == 1, f"the session lookup was asked {len(held)} times"
    assert f"PUT {link_path}" not in sent, "the link was sent before the lookup answered"
    assert f"GET /v1/spaces/{space_id}/content" not in sent, "the cached content was requested"

    # Answered, and still the space's session: the usual link follows.
    with page.expect_response(
        lambda response: response.request.method == "PUT" and _path(response.url) == link_path,
        timeout=_UI_MS,
    ) as link:
        held[0].continue_()
    assert link.value.status == 200, f"the link answered with {link.value.status}"
    page.unroute(is_lookup)
    cdp.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
    )


def test_opening_from_spaces_moves_on_when_another_session_now_holds_the_space(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Moved space {time.time_ns() % 1_000_000}"
    space_id, session_a = space_with_session(base, name)
    session_b = session(base)
    page.set_viewport_size({"width": 1280, "height": 800})

    # Opened from the list, the space is shown beside session A, which this tab remembers.
    page.goto(f"{base}/space", wait_until="load")
    _open_from_spaces_list(page, name)
    expect(page).to_have_url(re.compile(rf"/c/{session_a}(\?|$)"), timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)

    # Another tab then shows the space beside session B, so B is the space's session now.
    _go_to_session(page, f"/c/{session_b}")
    show_in_session(base, space_id, session_b)
    sent: list[str] = []
    page.on("request", lambda request: sent.append(f"{request.method} {_path(request.url)}"))

    _open_from_spaces_list(page, name)

    # The viewer ends on B, and the space is not linked back to A.
    expect(page).to_have_url(re.compile(rf"/c/{session_b}(\?|$)"), timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert f"PUT /v1/spaces/{space_id}/sessions/{session_a}" not in sent, "linked back to A"
    assert f"PUT /v1/spaces/{space_id}/sessions/{session_b}" in sent, "B was not linked"


def test_opening_from_spaces_leaves_a_viewer_who_went_elsewhere(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Left alone {time.time_ns() % 1_000_000}"
    space_id, session_a = space_with_session(base, name)
    session_b = session(base)
    session_c = session(base)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/space", wait_until="load")
    _open_from_spaces_list(page, name)
    expect(page).to_have_url(re.compile(rf"/c/{session_a}(\?|$)"), timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)

    # Another tab shows the space beside session B. This tab's reopen goes to A at once, and its
    # lookup of the space's session is held until the viewer has gone on to session C.
    _go_to_session(page, f"/c/{session_b}")
    show_in_session(base, space_id, session_b)
    lookup_path = f"/v1/spaces/{space_id}/session"
    held: list[Route] = []
    sent: list[str] = []

    def is_lookup(url: str) -> bool:
        return _path(url) == lookup_path

    def hold(route: Route) -> None:
        held.append(route)

    page.route(is_lookup, hold)
    page.on("request", lambda request: sent.append(f"{request.method} {_path(request.url)}"))
    with page.expect_request(lambda request: is_lookup(request.url), timeout=_UI_MS):
        _open_from_spaces_list(page, name)
    expect(page).to_have_url(re.compile(rf"/c/{session_a}(\?|$)"), timeout=_UI_MS)
    deadline = time.perf_counter() + _UI_MS / 1000
    while not held and time.perf_counter() < deadline:
        page.wait_for_timeout(10)
    assert len(held) == 1, f"the session lookup was held {len(held)} times"
    _go_to_session(page, f"/c/{session_c}")

    with page.expect_response(lambda response: _path(response.url) == lookup_path, timeout=_UI_MS):
        held[0].continue_()
    # Given time for the page to act on the answer, if it were going to.
    page.wait_for_timeout(500)
    expect(page).to_have_url(re.compile(rf"/c/{session_c}(\?|$)"), timeout=_UI_MS)
    assert f"PUT /v1/spaces/{space_id}/sessions/{session_b}" not in sent, "viewer was moved to B"
    page.unroute(is_lookup)
