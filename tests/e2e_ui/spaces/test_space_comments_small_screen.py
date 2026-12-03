"""E2E: space comments stack below a usable frame across small-screen profiles.

Closing comments restores frame height and toolbar focus.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_UI_MS = 20_000
_FRAME = 'iframe[title^="Space: "]'
_PANEL = '[data-testid="comments-panel"]'
_COMMENTS_BUTTON = re.compile(r"^Comments")
_CLOSE = re.compile(r"^Close comments$")

_PHONE_390 = pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844},
    is_mobile=True,
    has_touch=True,
)
_LANDSCAPE_1024 = pytest.mark.browser_context_args(
    viewport={"width": 1024, "height": 768},
    is_mobile=False,
    has_touch=True,
)
_SHORT_LANDSCAPE_568 = pytest.mark.browser_context_args(
    viewport={"width": 568, "height": 320},
    is_mobile=True,
    has_touch=True,
)
_TABLET_768 = pytest.mark.browser_context_args(
    viewport={"width": 768, "height": 1024},
    is_mobile=False,
    has_touch=True,
)


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run a server with ``OMNIGENT_FEATURES=spaces`` and yield its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("space_comments_small_screen"),
        env={
            "OMNIGENT_FEATURES": "spaces",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def _where_was_i_ids(base: str) -> set[str]:
    items = httpx.get(f"{base}/v1/spaces", timeout=10.0).json().get("items", [])
    return {s["id"] for s in items if s.get("name") == "Where was I?"}


def _create_where_was_i(page: Page, base: str) -> str:
    """Make the space from its template, as a viewer would, and return its new ID.

    The server is shared by the module's tests, so only a space that did not exist before counts.
    """
    existing = _where_was_i_ids(base)
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    page.get_by_role("button", name="Where was I?").click()
    page.get_by_role("button", name="Use template").click()

    def new_space_id() -> str | None:
        fresh = _where_was_i_ids(base) - existing
        return next(iter(fresh), None)

    poll_until(lambda: new_space_id() is not None, timeout_s=30.0)
    return str(new_space_id())


def _published(base: str, space_id: str) -> bool:
    items = httpx.get(f"{base}/v1/spaces", timeout=10.0).json().get("items", [])
    return any(s["id"] == space_id and s.get("published_revision") for s in items)


def _open_space(page: Page, base: str) -> Locator:
    space_id = _create_where_was_i(page, base)
    poll_until(lambda: _published(base, space_id), timeout_s=60.0)
    page.goto(f"{base}/space/{space_id}")
    frame = page.locator(_FRAME)
    expect(frame).to_be_visible(timeout=_UI_MS)
    return frame


def _box(locator: Locator) -> dict[str, float]:
    box = locator.bounding_box()
    assert box is not None, f"{locator} has no layout box"
    return box


def _assert_space_usable(page: Page, frame: Locator, min_height: float) -> None:
    viewport = page.viewport_size
    assert viewport is not None
    box = _box(frame)
    assert box["width"] >= 0.9 * viewport["width"], (
        f"the space frame is {box['width']:.0f}px wide in a {viewport['width']}px viewport"
    )
    assert box["height"] >= min_height, f"the space frame is only {box['height']:.0f}px tall"


def _assert_panel_stacked_below_space(page: Page, frame: Locator) -> None:
    viewport = page.viewport_size
    assert viewport is not None
    panel = page.locator(_PANEL)
    expect(panel).to_be_visible(timeout=_UI_MS)
    frame_box = _box(frame)
    panel_box = _box(panel)
    assert panel_box["y"] >= frame_box["y"] + frame_box["height"] - 1, (
        "the comments panel overlaps the space frame instead of sitting below it"
    )
    assert panel_box["y"] + panel_box["height"] <= viewport["height"] + 1, (
        "the comments panel is cut off below the viewport"
    )


def _check_space_and_comments(page: Page, base: str, min_frame_height: float = 240) -> None:
    frame = _open_space(page, base)
    comments_button = page.get_by_role("button", name=_COMMENTS_BUTTON)
    _assert_space_usable(page, frame, min_frame_height)
    before_height = _box(frame)["height"]

    comments_button.click()
    expect(page.locator(_PANEL)).to_be_visible(timeout=_UI_MS)
    _assert_space_usable(page, frame, min_frame_height)
    _assert_panel_stacked_below_space(page, frame)
    assert _box(frame)["height"] < before_height, "opening comments should take space height"

    close = page.get_by_role("button", name=_CLOSE)
    expect(close).to_be_visible(timeout=_UI_MS)
    close.click()
    expect(page.locator(_PANEL)).to_have_count(0)
    expect(comments_button).to_be_focused()
    assert _box(frame)["height"] == pytest.approx(before_height, abs=2)


@_PHONE_390
def test_space_keeps_usable_width_beside_comments_on_phone(page: Page, spaces_server: str) -> None:
    _check_space_and_comments(page, spaces_server)


@_TABLET_768
def test_space_keeps_usable_width_beside_comments_on_portrait_tablet(
    page: Page, spaces_server: str
) -> None:
    _check_space_and_comments(page, spaces_server)


@_LANDSCAPE_1024
def test_space_keeps_usable_width_beside_comments_in_landscape(
    page: Page, spaces_server: str
) -> None:
    _check_space_and_comments(page, spaces_server)


@_SHORT_LANDSCAPE_568
def test_space_keeps_usable_frame_beside_comments_in_short_landscape(
    page: Page, spaces_server: str
) -> None:
    _check_space_and_comments(page, spaces_server, min_frame_height=100)
