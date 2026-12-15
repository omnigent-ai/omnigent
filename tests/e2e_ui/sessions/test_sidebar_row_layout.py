"""Browser e2e coverage for compact sidebar session-row layout.

A wide sidebar keeps row actions absolutely positioned so hidden controls do not
consume title width. A desktop hover reveals those controls and reserves space
for them, while the session list scrolls behind a thin, always-reserved
scrollbar gutter. This test checks the real browser geometry that jsdom cannot
measure.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui._touch import ensure_sidebar_open
from tests.e2e_ui.conftest import _build_hello_world_bundle, set_session_title
from tests.e2e_ui.sessions._sidebar_helpers import patch_session

_SWIPE_ACTIONS_KEY = "omnigent:swipe-actions"


def _row(page: Page, session_id: str) -> Locator:
    """Locate the sidebar list item for *session_id* by its stable href."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def _seed_titled_session(base_url: str, title: str) -> str:
    """Create an unfiled session titled *title* and return its id."""
    response = post_session_bundle(
        httpx.post, f"{base_url}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    response.raise_for_status()
    session_id = response.json()["session_id"]
    set_session_title(base_url, session_id, title)
    return session_id


def _list_overflows(page: Page) -> bool:
    """Return whether the sidebar's session list currently scrolls."""
    return page.locator('aside[aria-label="Conversations"] nav').evaluate(
        "nav => nav.scrollHeight > nav.clientHeight"
    )


def _section_width(page: Page, title: str) -> float:
    """Return the rendered width of the sidebar section headed *title*."""
    section = page.locator("section").filter(
        has=page.get_by_role("button", name=title, exact=True)
    )
    box = section.bounding_box()
    assert box is not None
    return box["width"]


def _padding(locator: Locator) -> dict[str, float]:
    """Return the link's computed horizontal padding in CSS pixels."""
    return locator.evaluate(
        """element => {
            const style = getComputedStyle(element);
            return {
                left: parseFloat(style.paddingLeft),
                right: parseFloat(style.paddingRight),
            };
        }"""
    )


def _swipe(page: Page, row: Locator, delta_x: int) -> None:
    """Dispatch a partial touch gesture through the rendered row's handlers."""
    box = row.bounding_box()
    assert box is not None
    start_x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    row.evaluate(
        """(element, gesture) => {
            let captured = false;
            element.setPointerCapture = () => { captured = true; };
            element.hasPointerCapture = () => captured;
            element.releasePointerCapture = () => { captured = false; };
            const init = {
                bubbles: true,
                cancelable: true,
                pointerId: 1,
                pointerType: "touch",
                isPrimary: true,
                button: 0,
                buttons: 1,
                clientY: gesture.y,
            };
            element.dispatchEvent(new PointerEvent("pointerdown", {
                ...init,
                clientX: gesture.startX,
            }));
            element.dispatchEvent(new PointerEvent("pointermove", {
                ...init,
                clientX: gesture.startX + gesture.deltaX,
            }));
        }""",
        {"startX": start_x, "y": y, "deltaX": delta_x},
    )
    page.wait_for_timeout(250)


def _horizontal_edges(locator: Locator) -> dict[str, float]:
    """Read the browser's actual border-box edges, independent of CSS classes."""
    return locator.evaluate(
        """element => {
            const rect = element.getBoundingClientRect();
            const pixel = value => Math.round(value * 1000) / 1000;
            return {left: pixel(rect.left), right: pixel(rect.right)};
        }"""
    )




def _open_actions_panel(page: Page) -> Locator:
    """Skip a previous row's panel while its closing animation finishes."""
    return page.locator('[data-testid="session-actions-panel"][data-state="open"]')


@pytest.mark.parametrize("sidebar_width", [280, 320])
def test_session_row_uses_full_title_width_until_actions_are_revealed(
    page: Page,
    seeded_session: tuple[str, str],
    sidebar_width: int,
) -> None:
    """Wide actions reserve title space; narrow actions stay in a connected panel."""
    base_url, session_id = seeded_session
    title = f"e2e-sidebar-row-layout-{uuid.uuid4().hex[:12]}-with-a-long-session-title"
    set_session_title(base_url, session_id, title)

    page.add_init_script(
        'localStorage.setItem("omnigent:panel-size-preferences",'
        f" JSON.stringify({{sidebarWidthPx: {sidebar_width}}}));"
    )
    if sidebar_width == 280:
        page.clock.install()
    page.goto(f"{base_url}/c/{session_id}")

    row = _row(page, session_id)
    link = row.locator(f'a[href="/c/{session_id}"]')
    expect(link).to_be_visible(timeout=30_000)
    expect(link).to_have_css("height", "28px")
    expect(link).to_contain_text(title)

    # The 32px left inset aligns titles past the family gutter. Hidden desktop
    # actions reserve no width, so the right inset stays at 8px.
    assert _padding(link) == {"left": 32, "right": 8}

    # The list scrolls behind a thin, always-reserved gutter: narrow enough not
    # to claim a strip of sidebar width, and stable so the thumb cannot reflow rows.
    scrollbar_width = row.evaluate(
        """element => {
            let ancestor = element.parentElement;
            while (ancestor) {
                const style = getComputedStyle(ancestor);
                if (style.overflowY === "auto" || style.overflowY === "scroll") {
                    return style.scrollbarWidth;
                }
                ancestor = ancestor.parentElement;
            }
            return null;
        }"""
    )
    assert scrollbar_width == "thin"

    if sidebar_width == 280:
        row_box = row.bounding_box()
        assert row_box is not None
        page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=1))
        page.mouse.move(row_box["x"] + row_box["width"] / 2, row_box["y"] + row_box["height"] / 2)
    else:
        row.hover()
    if sidebar_width == 320:
        expect(row.get_by_test_id("quick-pin-conversation")).to_be_visible()
        expect(row.get_by_test_id("conversation-actions")).to_be_visible()
        expect(page.get_by_test_id("session-tooltip-content")).to_be_visible()
        assert _padding(link) == {"left": 32, "right": 80}
        return

    page.clock.run_for(32)
    panel = _open_actions_panel(page)
    expect(panel).to_be_visible()
    inline_pin = row.get_by_test_id("quick-pin-conversation")
    expect(inline_pin).to_have_css("opacity", "0")
    expect(inline_pin).to_have_css("pointer-events", "none")
    expect(panel.get_by_test_id("session-tooltip-content")).to_have_count(0)
    expect(panel).to_have_css("transform", "none")
    panel_element = panel.element_handle()
    assert panel_element is not None
    # The outer row-contents div anchors the HoverCard, not the inner link wrapper.
    trigger = link.locator('xpath=ancestor::div[@data-slot="hover-card-trigger"][1]')
    trigger_box = trigger.bounding_box()
    panel_box = panel.bounding_box()
    action_box = panel.get_by_role("button").first.bounding_box()
    assert trigger_box is not None and panel_box is not None and action_box is not None
    edge = trigger_box["x"] + trigger_box["width"]
    assert abs(panel_box["x"] - edge) <= 1
    assert _padding(link) == {"left": 32, "right": 8}

    action_x = action_box["x"] + action_box["width"] / 2
    action_y = action_box["y"] + action_box["height"] / 2
    page.mouse.move(edge - 4, action_y, steps=4)
    for x in (edge - 1, edge + 1, action_x):
        page.mouse.move(x, action_y, steps=4)
        expect(panel).to_be_visible()
        assert panel.evaluate("(element, original) => element === original", panel_element)
    expect(panel.get_by_test_id("session-tooltip-content")).to_have_count(0)
    page.clock.run_for(968)
    expect(panel.get_by_test_id("session-tooltip-content")).to_be_visible()
    assert panel.evaluate("(element, original) => element === original", panel_element)

    page.mouse.move(0, 0)
    page.clock.run_for(200)
    expect(panel).to_have_count(0)
    link.focus()
    page.keyboard.press("Tab")
    page.clock.run_for(250)
    expect(inline_pin).to_be_focused()
    expect(inline_pin).to_have_css("opacity", "1")
    expect(inline_pin).to_have_css("pointer-events", "auto")
    expect(panel).to_have_count(0)
    page.clock.resume()

    patch_session(
        base_url,
        session_id,
        labels={
            "omnigent.muted": "1",
            "omnigent.pinned": str(int(datetime.now(UTC).timestamp() * 1000)),
        },
    )
    poll_until(
        lambda: any(
            item["id"] == session_id
            for item in httpx.get(
                f"{base_url}/v1/sessions",
                params={"pinned": "true", "visibility": "all"},
                timeout=10.0,
            ).json()["data"]
        )
    )
    page.reload()
    expect(link).to_be_visible(timeout=30_000)
    badge = row.locator(
        '[data-testid="conversation-muted-icon"], [data-testid="session-state-badge"]'
    ).locator("xpath=..")
    expect(badge).to_have_count(1)
    row.hover()
    expect(badge).to_have_css("opacity", "1")
    panel = _open_actions_panel(page)
    panel_more = panel.get_by_test_id("conversation-actions")
    inline_more = row.get_by_test_id("conversation-actions")
    panel_more.click()
    expect(panel_more).to_have_attribute("aria-expanded", "true")
    expect(inline_more).to_have_attribute("aria-expanded", "false")
    expect(inline_more).to_have_css("opacity", "0")
    expect(badge).to_have_css("opacity", "1")
    assert _padding(link)["right"] == 32
    page.keyboard.press("Escape")
    page.mouse.move(0, 0)
    expect(panel).to_have_count(0)

    link.focus()
    page.keyboard.press("Tab")
    expect(inline_pin).to_be_focused()
    expect(badge).to_have_css("opacity", "0")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    expect(inline_more).to_be_focused()
    # The mouse arriving on the row doesn't take it from the keyboard.
    row.hover()
    expect(panel).to_have_count(0)
    page.keyboard.press("Enter")
    expect(inline_more).to_have_attribute("aria-expanded", "true")
    expect(inline_more).to_have_css("opacity", "1")
    expect(inline_more).to_have_css("pointer-events", "auto")
    expect(badge).to_have_css("opacity", "0")
    assert _padding(link)["right"] == 80
    expect(page.get_by_test_id("rename-conversation")).to_be_visible()
    expect(panel).to_have_count(0)
    page.keyboard.press("Escape")
    expect(inline_more).to_be_focused()
    inline_more.evaluate("element => element.blur()")
    expect(badge).to_have_css("opacity", "1")

    modifier = page.evaluate("""() => /Mac|iPhone|iPad|iPod/i.test(
      navigator.userAgentData?.platform ?? navigator.platform ?? navigator.userAgent ?? ''
    ) ? 'Meta' : 'Control'""")
    page.keyboard.down(modifier)
    expect(row.locator("[data-session-shortcut-hint]")).to_be_visible()
    expect(badge).to_have_css("opacity", "0")
    page.keyboard.up(modifier)

    other_id = _seed_titled_session(base_url, f"e2e-sidebar-click-{uuid.uuid4().hex[:12]}")
    try:
        page.reload()
        expect(page).to_have_url(f"{base_url}/c/{session_id}")
        other_link = _row(page, other_id).locator(f'a[href="/c/{other_id}"]')
        expect(other_link).to_be_visible(timeout=30_000)
        other_trigger = other_link.locator(
            'xpath=ancestor::div[@data-slot="hover-card-trigger"][1]'
        )
        other_trigger.scroll_into_view_if_needed()
        box = other_trigger.bounding_box()
        assert box is not None
        page.mouse.click(box["x"] + box["width"] - 12, box["y"] + box["height"] / 2)
        expect(page).to_have_url(f"{base_url}/c/{other_id}")
    finally:
        httpx.delete(f"{base_url}/v1/sessions/{other_id}", timeout=10.0)


def test_collapsing_sessions_keeps_the_sidebar_row_width(
    launch_browser: Callable[..., Browser],
    live_server: str,
) -> None:
    """Toggling Sessions in and out of overflow leaves the other rows' width alone.

    The list's scrollbar gutter stays reserved when the content fits, so the
    scrollbar appearing or disappearing cannot reflow the rows.
    """
    prefix = f"e2e-sidebar-gutter-{uuid.uuid4().hex[:8]}"
    session_ids = [_seed_titled_session(live_server, f"{prefix}-{i:02d}") for i in range(30)]
    # Headless Chromium hides scrollbars by default; keep them so the gutter
    # takes real width, as it does in desktop browsers.
    browser = launch_browser(ignore_default_args=["--hide-scrollbars"])
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(f"{live_server}/")
        sessions = page.get_by_role("button", name="Sessions", exact=True)
        # The list is windowed, so wait for any seeded row rather than the oldest one.
        seeded_rows = page.get_by_role("link", name=re.compile(rf"^{re.escape(prefix)}-\d+"))
        expect(seeded_rows.first).to_be_visible(timeout=30_000)
        assert _list_overflows(page)
        expanded_width = _section_width(page, "Projects")

        sessions.click()
        expect(sessions).to_have_attribute("aria-expanded", "false")
        assert not _list_overflows(page)
        assert _section_width(page, "Projects") == expanded_width

        sessions.click()
        expect(sessions).to_have_attribute("aria-expanded", "true")
        assert _list_overflows(page)
        assert _section_width(page, "Projects") == expanded_width
    finally:
        browser.close()
        for session_id in session_ids:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


@pytest.mark.parametrize("width", [390, 1280], ids=["narrow", "desktop"])
def test_session_row_keyboard_focus_outline_is_not_clipped(
    page: Page,
    seeded_session: tuple[str, str],
    width: int,
) -> None:
    """Keyboard focus outlines and control rings stay inside their clips."""
    base_url, session_id = seeded_session
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{base_url}/c/{session_id}?sidebar=open")
    ensure_sidebar_open(page)
    link = _row(page, session_id).locator(f'a[href="/c/{session_id}"]')
    expect(link).to_be_visible()
    for _ in range(60):
        page.keyboard.press("Tab")
        if link.evaluate("element => element === document.activeElement"):
            break
    expect(link).to_be_focused()
    outline = link.evaluate(
        """element => {
            const style = getComputedStyle(element);
            const width = parseFloat(style.outlineWidth);
            const offset = parseFloat(style.outlineOffset);
            const rect = element.getBoundingClientRect();
            const bounds = {
                left: rect.left - offset - width,
                right: rect.right + offset + width,
                top: rect.top - offset - width,
                bottom: rect.bottom + offset + width,
            };
            const clips = [];
            for (let ancestor = element.parentElement; ancestor;
                ancestor = ancestor.parentElement) {
                const overflow = getComputedStyle(ancestor);
                const box = ancestor.getBoundingClientRect();
                const left = box.left + ancestor.clientLeft;
                const top = box.top + ancestor.clientTop;
                if (overflow.overflowX !== 'visible') {
                    clips.push({axis: 'x', start: left, end: left + ancestor.clientWidth});
                }
                if (overflow.overflowY !== 'visible') {
                    clips.push({axis: 'y', start: top, end: top + ancestor.clientHeight});
                }
            }
            return {width, style: style.outlineStyle, color: style.outlineColor, bounds, clips};
        }"""
    )
    assert outline["width"] >= 2, outline
    assert outline["style"] not in ("none", "hidden"), outline
    assert outline["color"] not in ("transparent", "rgba(0, 0, 0, 0)"), outline
    assert outline["clips"], "the regression requires a clipping ancestor"
    for clip in outline["clips"]:
        start, end = ("left", "right") if clip["axis"] == "x" else ("top", "bottom")
        assert outline["bounds"][start] >= clip["start"] - 0.5, outline
        assert outline["bounds"][end] <= clip["end"] + 0.5, outline

    # Row controls exist only in the desktop layout (md, 1181px, and up).
    if width < 1181:
        return
    control_rings = []
    for test_id in (
        "quick-pin-conversation",
        "quick-archive-conversation",
        "conversation-actions",
    ):
        page.keyboard.press("Tab")
        control = _row(page, session_id).get_by_test_id(test_id)
        expect(control).to_be_focused()
        expect(control).to_have_css("opacity", "1")
        ring = control.evaluate(
            r"""element => {
                const style = getComputedStyle(element);
                const shadows = style.boxShadow.split(/,(?![^()]*\))/);
                let extent = 0;
                let ringWidth = 0;
                for (const shadow of shadows) {
                    const [offsetX = 0, offsetY = 0, blur = 0, spread = 0] =
                        (shadow.match(/-?\d+(?:\.\d+)?px/g) || []).map(parseFloat);
                    ringWidth = Math.max(ringWidth, spread);
                    if (!shadow.includes('inset')) {
                        extent = Math.max(extent,
                            spread + blur + Math.max(Math.abs(offsetX), Math.abs(offsetY)));
                    }
                }
                const rect = element.getBoundingClientRect();
                const row = element.closest('li');
                const frame = row.getBoundingClientRect();
                const clip = {
                    left: frame.left + row.clientLeft,
                    top: frame.top + row.clientTop,
                    right: frame.left + row.clientLeft + row.clientWidth,
                    bottom: frame.top + row.clientTop + row.clientHeight,
                };
                const bounds = {left: rect.left - extent, right: rect.right + extent,
                    top: rect.top - extent, bottom: rect.bottom + extent};
                const clipped = ['left', 'top'].filter(edge => bounds[edge] < clip[edge] - 0.05)
                    .concat(['right', 'bottom'].filter(edge => bounds[edge] > clip[edge] + 0.05));
                return {control: element.dataset.testid, ringWidth, bounds, clip, clipped,
                    shadow: style.boxShadow};
            }"""
        )
        assert ring["ringWidth"] >= 3, ring
        control_rings.append(ring)
    assert all(not ring["clipped"] for ring in control_rings), control_rings


def test_partial_swipe_reveal_is_adjacent_to_ellipsis_surface(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Real layout keeps left/delete and right/archive reveals gapless and disjoint."""
    base_url, session_id = seeded_session
    title = f"e2e-swipe-geometry-{uuid.uuid4().hex}-" + "must-ellipsis-" * 10
    set_session_title(base_url, session_id, title)
    page.add_init_script(
        f"""Object.defineProperty(navigator, "maxTouchPoints", {{value: 1}});
        localStorage.setItem(
            "{_SWIPE_ACTIONS_KEY}",
            JSON.stringify({{left: "delete", right: "archive"}}),
        )"""
    )

    for width in (390, 700):
        for delta_x, icon_class in ((-40, "lucide-trash-2"), (40, "lucide-archive")):
            page.set_viewport_size({"width": width, "height": 800})
            page.goto(f"{base_url}/c/{session_id}")
            open_sidebar = page.get_by_role("button", name="Open sidebar")
            if open_sidebar.is_visible():
                open_sidebar.click()
            row = _row(page, session_id)
            link = row.locator(f'a[href="/c/{session_id}"]')
            expect(link).to_be_visible(timeout=30_000)
            expect(link).to_contain_text(title)
            page.wait_for_function(
                """() => Math.abs(document.querySelector('aside[aria-label="Conversations"]')
                    .getBoundingClientRect().left) < 0.01"""
            )
            resting_edges = _horizontal_edges(row)

            _swipe(page, row, delta_x)
            reveal = row.get_by_test_id("conversation-swipe-reveal")
            surface = row.get_by_test_id("conversation-swipe-surface")
            expect(reveal).to_be_visible()
            expect(reveal.locator(f"svg.{icon_class}")).to_have_count(1)
            expect(surface.get_by_test_id("conversation-actions")).to_have_count(1)

            title_span = link.locator("span.truncate").first
            assert title_span.evaluate("element => element.scrollWidth > element.clientWidth")

            reveal_edges = _horizontal_edges(reveal)
            surface_edges = _horizontal_edges(surface)
            swiping_edges = _horizontal_edges(row)
            assert swiping_edges == pytest.approx(resting_edges, abs=0.05)
            assert surface_edges["left"] == pytest.approx(
                resting_edges["left"] + delta_x, abs=0.05
            )
            assert surface_edges["right"] == pytest.approx(
                resting_edges["right"] + delta_x, abs=0.05
            )
            if delta_x < 0:
                assert surface_edges["right"] == reveal_edges["left"]
                assert reveal_edges["right"] == pytest.approx(resting_edges["right"], abs=0.05)
            else:
                assert reveal_edges["right"] == surface_edges["left"]
                assert reveal_edges["left"] == pytest.approx(resting_edges["left"], abs=0.05)
