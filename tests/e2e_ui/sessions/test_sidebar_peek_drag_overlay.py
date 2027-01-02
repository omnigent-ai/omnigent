"""Session drags in the peek sidebar keep the preview on the pointer and drop where released."""

from __future__ import annotations

import contextlib
import re
import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle
from tests.e2e_ui.sessions._sidebar_helpers import (
    sidebar_row,
    wait_for_sidebar_collapse,
    wait_for_sidebar_peek,
)

# A visible dot glued to the real pointer so recorded failure footage shows
# the preview drifting away from the cursor. Inert for assertions.
_CURSOR_DOT_JS = """
() => {
  const d = document.createElement('div');
  d.style.cssText = 'position:fixed;z-index:2147483647;width:14px;height:14px;'
    + 'border-radius:50%;background:rgba(255,45,85,.9);border:2px solid white;'
    + 'pointer-events:none;transform:translate(-50%,-50%);left:-100px;top:-100px;'
    + 'box-shadow:0 0 6px rgba(0,0,0,.5)';
  document.body.appendChild(d);
  window.addEventListener('pointermove', (e) => {
    d.style.left = e.clientX + 'px';
    d.style.top = e.clientY + 'px';
  }, true);
}
"""


def _seed_titled_session(base_url: str, title: str) -> str:
    create = post_session_bundle(
        httpx.post, f"{base_url}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    create.raise_for_status()
    session_id = create.json()["session_id"]
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}", json={"title": title}, timeout=10.0
    ).raise_for_status()
    return session_id


def _drag_and_measure_jump(page: Page, title: str) -> tuple[float, float]:
    """Drag the row ``title`` and return the overlay's offset from the pointer.

    Returns (dx, dy) between where the drag preview actually renders and where
    a preview glued to the cursor would sit (the row's rect at grab time plus
    the pointer's travel). A correct drag returns (0, 0).
    """
    row = page.get_by_role("link", name=title, exact=True)
    expect(row).to_be_visible()
    box = row.bounding_box()
    assert box is not None
    grab_x, grab_y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(grab_x, grab_y)
    page.mouse.down()
    # Pass the 5px MouseSensor activation distance, then travel.
    page.mouse.move(grab_x + 4, grab_y + 4)
    page.mouse.move(grab_x + 12, grab_y + 12)
    target_x, target_y = grab_x + 60, grab_y + 80
    page.mouse.move(target_x, target_y, steps=10)
    page.wait_for_timeout(400)

    overlay = page.locator('div[class*="max-w-[16rem]"]').filter(has_text=title)
    expect(overlay.first).to_be_visible()
    overlay_box = overlay.first.bounding_box()
    assert overlay_box is not None

    # Wander while holding so the (mis)alignment is obvious in recordings.
    page.mouse.move(target_x + 40, target_y - 30, steps=10)
    page.mouse.move(target_x, target_y, steps=10)
    page.wait_for_timeout(600)

    # Cancel: measurement must not file the session anywhere.
    page.keyboard.press("Escape")
    page.mouse.up()
    page.wait_for_timeout(200)

    expected_x = box["x"] + (target_x - grab_x)
    expected_y = box["y"] + (target_y - grab_y)
    return overlay_box["x"] - expected_x, overlay_box["y"] - expected_y


def _peek_sidebar(page: Page) -> None:
    # Close via the button so this works across platform shortcut mappings.
    page.get_by_role("button", name="Close sidebar", exact=True).click()
    toggle = page.get_by_role("button", name="Open sidebar")
    expect(toggle).to_be_visible()
    wait_for_sidebar_collapse(page)
    toggle_box = toggle.bounding_box()
    assert toggle_box is not None
    page.mouse.move(
        toggle_box["x"] + toggle_box["width"] / 2,
        toggle_box["y"] + toggle_box["height"] / 2,
    )
    wait_for_sidebar_peek(page)


def _drag_row_and_hover(page: Page, session_id: str, target_x: float, target_y: float) -> None:
    """Drag a session other than the open one; only those mount split drop zones over the chat."""
    row_box = sidebar_row(page, session_id).bounding_box()
    assert row_box is not None
    grab_x, grab_y = row_box["x"] + 60, row_box["y"] + row_box["height"] / 2
    page.mouse.move(grab_x, grab_y)
    page.mouse.down()
    page.mouse.move(grab_x + 4, grab_y + 4)
    page.mouse.move(grab_x + 12, grab_y + 12)
    page.mouse.move(target_x, target_y, steps=20)
    # Hold longer than the peek card's 200 ms close delay, as a person would.
    page.wait_for_timeout(500)


def _seed_rows(base_url: str, count: int = 8) -> tuple[list[str], list[str]]:
    run = uuid.uuid4().hex[:6]
    titles = [f"drag-{run}-{i:02d}" for i in range(count)]
    return titles, [_seed_titled_session(base_url, t) for t in titles]


def _cleanup(base_url: str, session_ids: list[str]) -> None:
    for session_id in session_ids:
        with contextlib.suppress(httpx.HTTPError):
            httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)


def test_peek_drag_overlay_tracks_pointer(page: Page, seeded_session: tuple[str, str]) -> None:
    """Dragging a session inside the PEEKING sidebar keeps the preview on the cursor."""
    base_url, session_id = seeded_session
    titles, sids = _seed_rows(base_url)
    try:
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_role("link", name=titles[-1], exact=True)).to_be_visible(timeout=15000)
        page.evaluate(_CURSOR_DOT_JS)

        _peek_sidebar(page)

        dx, dy = _drag_and_measure_jump(page, titles[0])
        assert abs(dx) <= 2 and abs(dy) <= 2, (
            f"drag preview jumped ({dx:.1f}, {dy:.1f})px away from the cursor while "
            "the sidebar was peeking (dnd-kit DragOverlay anchored to the translated "
            "aside instead of the viewport)"
        )
    finally:
        _cleanup(base_url, sids)


def test_docked_drag_overlay_tracks_pointer(page: Page, seeded_session: tuple[str, str]) -> None:
    """Baseline: the docked-sidebar drag already tracks the cursor and must stay so."""
    base_url, session_id = seeded_session
    titles, sids = _seed_rows(base_url)
    try:
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_role("link", name=titles[-1], exact=True)).to_be_visible(timeout=15000)
        page.evaluate(_CURSOR_DOT_JS)

        dx, dy = _drag_and_measure_jump(page, titles[0])
        assert abs(dx) <= 2 and abs(dy) <= 2, (
            f"drag preview jumped ({dx:.1f}, {dy:.1f})px away from the cursor in the "
            "docked sidebar"
        )
    finally:
        _cleanup(base_url, sids)


@pytest.mark.parametrize("peek", [False, True], ids=["docked", "peek"])
def test_drop_on_folder_files_session(
    page: Page, seeded_session: tuple[str, str], peek: bool
) -> None:
    """Releasing a session over a folder header files it there and keeps the chat as is."""
    base_url, session_id = seeded_session
    titles, sids = _seed_rows(base_url, count=4)
    folder = f"Drop folder {uuid.uuid4().hex[:6]}"
    project_id: str | None = None
    dragged_id = sids[1]
    try:
        project = httpx.post(f"{base_url}/v1/projects", json={"name": folder}, timeout=10.0)
        project.raise_for_status()
        project_id = project.json()["id"]
        member_id = _seed_titled_session(base_url, f"{folder} member")
        sids.append(member_id)
        httpx.patch(
            f"{base_url}/v1/sessions/{member_id}", json={"project_id": project_id}, timeout=10.0
        ).raise_for_status()
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_role("link", name=titles[-1], exact=True)).to_be_visible(timeout=15000)
        page.evaluate(_CURSOR_DOT_JS)
        if peek:
            _peek_sidebar(page)

        header = page.get_by_role("button", name=folder, exact=True)
        expect(header).to_be_visible()
        header_box = header.bounding_box()
        assert header_box is not None
        _drag_row_and_hover(
            page, dragged_id, header_box["x"] + 40, header_box["y"] + header_box["height"] / 2
        )
        page.mouse.up()

        def filed() -> bool:
            response = httpx.get(f"{base_url}/v1/sessions/{dragged_id}", timeout=10.0)
            return response.json().get("project_id") == project_id

        try:
            poll_until(filed, timeout_s=5.0, interval_s=0.25)
        except AssertionError:
            raise AssertionError(
                f"session released over folder {folder!r} was not filed into it; the page "
                f"is at {page.url.removeprefix(base_url)} with "
                f"{page.locator('[data-grid-session]').count()} chat pane(s)"
            ) from None
        expect(page).to_have_url(f"{base_url}/c/{session_id}")
        expect(page.locator("[data-grid-session]")).to_have_count(1)
    finally:
        _cleanup(base_url, sids)
        if project_id is not None:
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{base_url}/v1/projects/{project_id}", timeout=10.0)


@pytest.mark.parametrize("peek", [False, True], ids=["docked", "peek"])
def test_drop_on_row_reorders_session(
    page: Page, seeded_session: tuple[str, str], peek: bool
) -> None:
    """Releasing a session over another row moves it to that slot."""
    base_url, session_id = seeded_session
    titles, sids = _seed_rows(base_url, count=4)
    try:
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_role("link", name=titles[-1], exact=True)).to_be_visible(timeout=15000)
        page.evaluate(_CURSOR_DOT_JS)
        if peek:
            _peek_sidebar(page)

        def seeded_order() -> list[str]:
            listed = page.locator("li[data-sidebar-session-id]").evaluate_all(
                "rows => rows.map((row) => row.dataset.sidebarSessionId)"
            )
            return [listed_id for listed_id in listed if listed_id in sids]

        before = seeded_order()
        assert sorted(before) == sorted(sids), before
        target_box = sidebar_row(page, before[1]).bounding_box()
        assert target_box is not None
        _drag_row_and_hover(
            page, before[-1], target_box["x"] + 60, target_box["y"] + target_box["height"] / 2
        )
        expect(page.get_by_test_id("session-order-insertion")).to_be_visible()
        page.mouse.up()

        expected = [before[0], before[-1], before[1], before[2]]
        poll_until(lambda: seeded_order() == expected, timeout_s=5.0, interval_s=0.25)
        expect(page).to_have_url(f"{base_url}/c/{session_id}")
    finally:
        _cleanup(base_url, sids)


def test_peek_drag_out_over_chat_splits_it(page: Page, seeded_session: tuple[str, str]) -> None:
    """A session dragged from the peeking sidebar out over the chat opens as a split."""
    base_url, session_id = seeded_session
    titles, sids = _seed_rows(base_url, count=3)
    try:
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_role("link", name=titles[-1], exact=True)).to_be_visible(timeout=15000)
        page.evaluate(_CURSOR_DOT_JS)
        _peek_sidebar(page)

        row_box = sidebar_row(page, sids[1]).bounding_box()
        assert row_box is not None
        grab_x, grab_y = row_box["x"] + 60, row_box["y"] + row_box["height"] / 2
        page.mouse.move(grab_x, grab_y)
        page.mouse.down()
        page.mouse.move(grab_x + 4, grab_y + 4)
        page.mouse.move(grab_x + 12, grab_y + 12)
        zone = page.locator(f'[data-grid-session="{session_id}"] [data-grid-drop-edge="right"]')
        zone_box = zone.bounding_box()
        assert zone_box is not None
        page.mouse.move(
            zone_box["x"] + zone_box["width"] / 2, zone_box["y"] + zone_box["height"] / 2, steps=20
        )
        page.wait_for_timeout(600)
        expect(page.get_by_test_id("grid-drop-ghost")).to_be_visible()
        page.mouse.up()

        expect(page).to_have_url(re.compile(r"/grid/"))
        expect(page.locator("[data-grid-session]")).to_have_count(2)
        split_box = page.locator(f'[data-grid-session="{sids[1]}"]').bounding_box()
        chat_box = page.locator(f'[data-grid-session="{session_id}"]').bounding_box()
        assert split_box is not None and chat_box is not None
        assert split_box["x"] > chat_box["x"], (split_box, chat_box)
    finally:
        _cleanup(base_url, sids)
