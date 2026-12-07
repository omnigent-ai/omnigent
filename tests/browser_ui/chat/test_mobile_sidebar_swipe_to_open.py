"""Swiping right across the chat opens the mobile sidebar, as in the ChatGPT app.

The SPA runs as a plain touch browser (the Android shell has no native edge
swipe, since the system back gesture owns both screen edges), so every swipe is
a real CDP touch sequence. At wide-phone sizes the open sidebar sits beside the
chat instead of over it.
"""

from __future__ import annotations

import json
import time
from functools import wraps

import pytest
from playwright.sync_api import CDPSession, Page, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract

_DRAWER = 'aside[aria-label="Conversations"]'
_COMPOSER = "Message the agent"


def _dump_input_on_failure(test):
    @wraps(test)
    def run(**kwargs):
        try:
            return test(**kwargs)
        except Exception as error:
            try:
                events = kwargs["page"].evaluate("() => window.__swipeEvents ?? []")
                error.add_note("Swipe input events:\n" + json.dumps(events, indent=2))
            except Exception as diagnostic_error:
                error.add_note(f"Could not read swipe input events: {diagnostic_error}")
            raise

    return run


def _record_input(page: Page) -> None:
    page.evaluate(
        """() => {
          if (window.__swipeEvents) return;
          const events = window.__swipeEvents = [];
          for (const type of [
            'touchstart', 'touchmove', 'touchend', 'touchcancel',
            'pointerdown', 'pointermove', 'pointerup', 'pointercancel',
          ]) {
            window.addEventListener(type, event => {
              const point = event.touches?.[0] ?? event.changedTouches?.[0] ?? event;
              const target = event.target instanceof Element ? event.target : null;
              const record = {
                type: event.type,
                timeStamp: event.timeStamp,
                wallTimeMs: Date.now(),
                clientX: point.clientX ?? null,
                clientY: point.clientY ?? null,
                targetTag: target?.tagName ?? null,
                targetTestId: target?.getAttribute('data-testid') ?? null,
                defaultPrevented: event.defaultPrevented,
                drawerLeft: document.querySelector('aside[aria-label="Conversations"]')
                  ?.getBoundingClientRect().left ?? null,
              };
              events.push(record);
            }, { capture: true, passive: true });
          }
        }"""
    )


def _send_touch(cdp: CDPSession, params: dict) -> None:
    print("Swipe CDP send: " + json.dumps({"wallTimeMs": time.time() * 1000, **params}))
    cdp.send("Input.dispatchTouchEvent", params)


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "viewport": {"width": 390, "height": 844},
        "has_touch": True,
        "is_mobile": True,
    }


def _open_app(page: Page, chat: ChatSessionContract) -> CDPSession:
    page.goto(chat.url)
    expect(page.get_by_label(_COMPOSER)).to_be_visible()
    expect(page.locator(_DRAWER)).to_have_attribute("data-collapsed", "true")
    return page.context.new_cdp_session(page)


def _drawer_box(page: Page) -> dict[str, float]:
    return page.evaluate(
        f"""() => {{
          const r = document.querySelector('{_DRAWER}').getBoundingClientRect();
          return {{ left: r.left, right: r.right, width: r.width }};
        }}"""
    )


def _expect_drawer_open(page: Page) -> None:
    expect(page.locator(_DRAWER)).not_to_have_attribute("data-collapsed", "true")
    page.wait_for_function(
        f"() => document.querySelector('{_DRAWER}').getBoundingClientRect().x > -1"
    )


def _expect_drawer_closed(page: Page) -> None:
    expect(page.locator(_DRAWER)).to_have_attribute("data-collapsed", "true")
    page.wait_for_function(
        f"() => document.querySelector('{_DRAWER}').getBoundingClientRect().right < 1"
    )


def _drag(
    cdp: CDPSession,
    page: Page,
    *,
    x: float,
    y: float,
    dx: float = 0,
    dy: float = 0,
    steps: int,
    step_ms: int,
    pause_after_start_ms: int = 0,
) -> dict[str, float]:
    """Drag one finger by (dx, dy); return the drawer's box just before lifting."""
    _record_input(page)
    # The hook measures event timestamps, so scheduling delays must not become a hold.
    start_time = time.time()
    step_seconds = step_ms / 1000
    _send_touch(
        cdp,
        {"type": "touchStart", "touchPoints": [{"x": x, "y": y}], "timestamp": start_time},
    )
    if pause_after_start_ms:
        page.wait_for_timeout(pause_after_start_ms)
    for step in range(1, steps + 1):
        point = {"x": x + dx * step / steps, "y": y + dy * step / steps}
        _send_touch(
            cdp,
            {
                "type": "touchMove",
                "touchPoints": [point],
                "timestamp": start_time + step * step_seconds,
            },
        )
        page.wait_for_timeout(step_ms)
    box_before_lift = _drawer_box(page)
    _send_touch(
        cdp,
        {
            "type": "touchEnd",
            "touchPoints": [],
            "timestamp": start_time + (steps + 1) * step_seconds,
        },
    )
    return box_before_lift


def _drag_without_timestamps(
    cdp: CDPSession,
    page: Page,
    *,
    x: float,
    y: float,
    dx: float = 0,
    dy: float = 0,
    steps: int,
    step_ms: int,
) -> dict[str, float]:
    """Reproduce a delayed first move with the original CDP event timing."""
    _record_input(page)
    _send_touch(cdp, {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    page.wait_for_timeout(320)
    for step in range(1, steps + 1):
        point = {"x": x + dx * step / steps, "y": y + dy * step / steps}
        _send_touch(cdp, {"type": "touchMove", "touchPoints": [point]})
        page.wait_for_timeout(step_ms)
    box_before_lift = _drawer_box(page)
    _send_touch(cdp, {"type": "touchEnd", "touchPoints": []})
    return box_before_lift


def _first_touchmove_gap(page: Page) -> float:
    return page.evaluate(
        """() => {
          const start = window.__swipeEvents.find(event => event.type === 'touchstart');
          const move = window.__swipeEvents.find(event => event.type === 'touchmove');
          return move.timeStamp - start.timeStamp;
        }"""
    )


@_dump_input_on_failure
def test_proof_late_first_move_without_timestamps_is_refused(
    page: Page, chat_session_contract
) -> None:
    """A delayed untimestamped move must reproduce the fully closed drawer."""
    chat = chat_session_contract
    chat.seed_sidebar_sessions([f"Swipe demo session {index:02d}" for index in range(1, 7)])
    cdp = _open_app(page, chat)
    composer = page.get_by_label(_COMPOSER)
    composer.focus()
    expect(composer).to_be_focused()

    box = _drag_without_timestamps(cdp, page, x=80, y=420, dx=200, steps=16, step_ms=30)
    gap = _first_touchmove_gap(page)
    assert abs(box["left"] + box["width"]) < 1, (
        f"the delayed move moved the drawer: {box}; first touchmove gap={gap} ms"
    )
    _expect_drawer_closed(page)
    assert gap >= 250, f"the move did not reach the hold cutoff: first touchmove gap={gap} ms"


@_dump_input_on_failure
def test_proof_late_first_move_with_timestamps_still_opens(
    page: Page, chat_session_contract
) -> None:
    """A delayed CDP send must retain the intended gesture time when timestamped."""
    chat = chat_session_contract
    chat.seed_sidebar_sessions([f"Swipe demo session {index:02d}" for index in range(1, 7)])
    cdp = _open_app(page, chat)
    composer = page.get_by_label(_COMPOSER)
    composer.focus()
    expect(composer).to_be_focused()

    box = _drag(cdp, page, x=80, y=420, dx=200, steps=16, step_ms=30, pause_after_start_ms=320)
    gap = _first_touchmove_gap(page)
    assert abs(box["left"] - (200 - box["width"])) < 30, (
        f"the drawer did not track the delayed move: {box}; first touchmove gap={gap} ms"
    )
    _expect_drawer_open(page)
    assert gap < 250, f"timestamps did not preserve the cadence: first touchmove gap={gap} ms"


@_dump_input_on_failure
def test_swipe_right_opens_drawer(page: Page, chat_session_contract) -> None:
    """CUJ-1: a right swipe across the chat slides the drawer open under the finger."""
    chat = chat_session_contract
    chat.seed_sidebar_sessions([f"Swipe demo session {index:02d}" for index in range(1, 7)])
    cdp = _open_app(page, chat)
    composer = page.get_by_label(_COMPOSER)
    composer.focus()
    expect(composer).to_be_focused()

    box = _drag(cdp, page, x=80, y=420, dx=200, steps=16, step_ms=30)
    # Slow enough to open by distance (past a third of the drawer), not as a flick.
    expected_left = 200 - box["width"]
    assert abs(box["left"] - expected_left) < 30, f"the drawer did not track the finger: {box}"
    _expect_drawer_open(page)
    expect(page.locator(_DRAWER).get_by_text("Swipe demo session 01")).to_be_visible()
    # On iOS a still-focused composer keeps the soft keyboard up over the drawer.
    expect(composer).not_to_be_focused()
    assert page.url == chat.url

    # The existing left swipe still closes it.
    _drag(cdp, page, x=390 - 20, y=500, dx=-240, steps=16, step_ms=30)
    _expect_drawer_closed(page)


@_dump_input_on_failure
def test_short_vertical_and_edge_drags_leave_drawer_closed(
    page: Page, chat_session_contract
) -> None:
    """CUJ-2: a short drag, a scroll, or a swipe from the OS back-gesture edge does nothing."""
    chat = chat_session_contract
    cdp = _open_app(page, chat)

    box = _drag(cdp, page, x=80, y=420, dx=70, steps=7, step_ms=40)
    assert box["right"] > 30, f"the drawer did not follow the short drag: {box}"
    _expect_drawer_closed(page)

    _drag(cdp, page, x=200, y=600, dx=20, dy=-300, steps=14, step_ms=16)
    _expect_drawer_closed(page)

    box = _drag(cdp, page, x=8, y=420, dx=260, steps=16, step_ms=30)
    assert box["right"] < 1, f"an edge swipe moved the drawer: {box}"
    _expect_drawer_closed(page)


@_dump_input_on_failure
def test_wide_phone_docks_sidebar_beside_chat(page: Page, chat_session_contract) -> None:
    """CUJ-3: on an unfolded foldable the open sidebar pushes the chat instead of covering it."""
    chat = chat_session_contract
    page.set_viewport_size({"width": 720, "height": 760})
    cdp = _open_app(page, chat)
    composer = page.get_by_label(_COMPOSER)
    composer_left_closed = composer.bounding_box()["x"]  # type: ignore[index]

    _drag(cdp, page, x=200, y=420, dx=220, steps=16, step_ms=30)
    _expect_drawer_open(page)
    expect(page.get_by_test_id("sidebar-scrim")).to_have_count(0)
    page.wait_for_function(
        f"() => document.querySelector('{_DRAWER}').getBoundingClientRect().width > 300"
    )
    drawer = _drawer_box(page)
    page.wait_for_function(
        "([el, right]) => el.getBoundingClientRect().x >= right - 1",
        arg=[composer.element_handle(), drawer["right"]],
    )
    composer_box = composer.bounding_box()
    assert composer_box is not None
    assert composer_box["x"] >= drawer["right"] - 1, (
        f"the sidebar covers the chat: drawer={drawer} composer={composer_box}"
    )
    assert composer_box["x"] > composer_left_closed
    # The chat stays usable while the sidebar is docked.
    composer.tap()
    _expect_drawer_open(page)

    page.locator(_DRAWER).get_by_role("button", name="Close sidebar").tap()
    _expect_drawer_closed(page)
