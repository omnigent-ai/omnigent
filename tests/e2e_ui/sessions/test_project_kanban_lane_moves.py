"""Browser e2e for moving project board cards to any lane by hand.

A project holds three sessions: one failed, one running and one idle. Dragging
the failed card from Needs attention to Done keeps it there across a reload
until the session changes; its next turn returns it to its live lane. Cards also
drag between other lanes, and dragging one back to its live lane clears the
choice. On a phone, which shows one lane at a time, the card menu's **Move to**
does the same.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_PLACEMENTS_STORAGE_KEY = "omnigent:project-kanban-placements"
# Long enough for a viewer of a recording to read each state; no pause otherwise.
_HOLD_MS = 1500 if os.environ.get("OMNIGENT_E2E_RECORD_DIR") else 0
_VIEWPORT = {"width": 1440, "height": 900}
_PHONE_VIEWPORT = {"width": 390, "height": 844}


@pytest.fixture
def browser_context_args(browser_context_args: dict[str, Any]) -> dict[str, Any]:
    """Show all five lanes, and record them at full size when recording is on."""
    return {**browser_context_args, "viewport": _VIEWPORT, "record_video_size": _VIEWPORT}


@dataclass(frozen=True)
class _ProjectBoard:
    base_url: str
    project_name: str
    failed_id: str
    failed_title: str
    running_title: str
    idle_id: str
    idle_title: str


def _publish_status(base_url: str, session_id: str, status: str, turn: str) -> None:
    """Report a session status the way a native harness forwarder does."""
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": status, "response_id": f"turn_{turn}"},
        },
        timeout=10.0,
    ).raise_for_status()


@pytest.fixture
def project_board(live_server: str) -> Iterator[_ProjectBoard]:
    """A project with a failed, a running and an idle session."""
    uniq = uuid.uuid4().hex[:6]
    project_name = f"Release {uniq}"
    project = httpx.post(f"{live_server}/v1/projects", json={"name": project_name}, timeout=10.0)
    project.raise_for_status()
    project_id = project.json()["id"]
    session_ids: list[str] = []
    titles = ("Write release notes", "Run migration", "Fix login bug")
    try:
        for title in titles:
            created = post_session_bundle(
                httpx.post, f"{live_server}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            session_ids.append(session_id)
            httpx.patch(
                f"{live_server}/v1/sessions/{session_id}",
                json={"title": title, "project_id": project_id},
                timeout=10.0,
            ).raise_for_status()
        idle_id, running_id, failed_id = session_ids
        _publish_status(live_server, running_id, "running", "1")
        _publish_status(live_server, failed_id, "running", "1")
        _publish_status(live_server, failed_id, "failed", "1")
        yield _ProjectBoard(
            base_url=live_server,
            project_name=project_name,
            failed_id=failed_id,
            failed_title=titles[2],
            running_title=titles[1],
            idle_id=idle_id,
            idle_title=titles[0],
        )
    finally:
        for session_id in reversed(session_ids):
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        with contextlib.suppress(httpx.HTTPError):
            httpx.delete(f"{live_server}/v1/projects/{project_id}", timeout=10.0)


def _lane(page: Page, column: str) -> Locator:
    return page.get_by_test_id(f"kanban-column-{column}")


def _card(page: Page, title: str, *, column: str | None = None) -> Locator:
    scope = _lane(page, column) if column else page.get_by_test_id("project-kanban-board")
    return scope.get_by_test_id("kanban-card").filter(has=page.get_by_text(title, exact=True))


def _drag(page: Page, card: Locator, column: str) -> None:
    """Drag *card* onto *column* with the mouse, past the board's 5px activation distance."""
    source = card.bounding_box()
    target = _lane(page, column).bounding_box()
    assert source is not None and target is not None
    page.mouse.move(source["x"] + source["width"] / 2, source["y"] + 20)
    page.mouse.down()
    page.mouse.move(source["x"] + source["width"] / 2 + 10, source["y"] + 30, steps=5)
    page.mouse.move(target["x"] + target["width"] / 2, target["y"] + 120, steps=20)
    page.wait_for_timeout(_HOLD_MS / 2)
    page.mouse.up()


def _placements(page: Page) -> dict[str, Any]:
    stored = page.evaluate(f"localStorage.getItem({_PLACEMENTS_STORAGE_KEY!r})")
    return json.loads(stored) if stored else {}


def test_failed_session_dragged_to_done_stays_until_its_next_turn(
    request: pytest.FixtureRequest, project_board: _ProjectBoard
) -> None:
    """A failed card dropped on Done stays there across a reload until the session changes."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{project_board.base_url}/projects/{project_board.project_name}")
    failed = _card(page, project_board.failed_title, column="Needs attention")
    expect(failed).to_be_visible(timeout=30_000)
    page.wait_for_timeout(_HOLD_MS)

    _drag(page, failed, "Done")

    expect(_card(page, project_board.failed_title, column="Done")).to_be_visible()
    expect(_card(page, project_board.failed_title, column="Needs attention")).to_have_count(0)
    assert _placements(page)[project_board.failed_id]["lane"] == "Done"
    page.wait_for_timeout(_HOLD_MS)

    page.reload()
    expect(_card(page, project_board.failed_title, column="Done")).to_be_visible(timeout=30_000)
    page.wait_for_timeout(_HOLD_MS)

    # The session's next turn changes its state, so the live lane takes over again.
    _publish_status(project_board.base_url, project_board.failed_id, "running", "2")
    expect(_card(page, project_board.failed_title, column="Working")).to_be_visible(timeout=30_000)
    page.wait_for_timeout(_HOLD_MS)
    _publish_status(project_board.base_url, project_board.failed_id, "failed", "2")
    expect(_card(page, project_board.failed_title, column="Needs attention")).to_be_visible(
        timeout=30_000
    )
    page.wait_for_timeout(_HOLD_MS * 2)


def test_cards_drag_between_any_lanes_and_back(
    request: pytest.FixtureRequest, project_board: _ProjectBoard
) -> None:
    """Running and idle cards move to other lanes; dropping one on its live lane clears it."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{project_board.base_url}/projects/{project_board.project_name}")
    running = _card(page, project_board.running_title, column="Working")
    expect(running).to_be_visible(timeout=30_000)
    expect(_card(page, project_board.idle_title, column="Done")).to_be_visible(timeout=30_000)
    page.wait_for_timeout(_HOLD_MS)

    _drag(page, running, "Done")
    expect(_card(page, project_board.running_title, column="Done")).to_be_visible()
    page.wait_for_timeout(_HOLD_MS)

    _drag(page, _card(page, project_board.idle_title, column="Done"), "Draft")
    expect(_card(page, project_board.idle_title, column="Draft")).to_be_visible()
    assert _placements(page)[project_board.idle_id]["lane"] == "Draft"
    page.wait_for_timeout(_HOLD_MS)

    _drag(page, _card(page, project_board.idle_title, column="Draft"), "Done")
    expect(_card(page, project_board.idle_title, column="Done")).to_be_visible()
    assert project_board.idle_id not in _placements(page)
    page.wait_for_timeout(_HOLD_MS * 2)


@pytest.mark.browser_context_args(
    viewport=_PHONE_VIEWPORT,
    record_video_size=_PHONE_VIEWPORT,
    is_mobile=True,
    has_touch=True,
)
def test_phone_card_menu_moves_a_failed_session_to_done(
    request: pytest.FixtureRequest, project_board: _ProjectBoard
) -> None:
    """On a phone's one-lane tabs, the card menu's Move to files the card in another lane."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{project_board.base_url}/projects/{project_board.project_name}")
    failed = _card(page, project_board.failed_title, column="Needs attention")
    expect(failed).to_be_visible(timeout=30_000)
    page.wait_for_timeout(_HOLD_MS)

    page.get_by_role("button", name=f"Actions for {project_board.failed_title}").tap()
    move_to_done = page.get_by_test_id("kanban-card-move-to-Done")
    expect(move_to_done).to_be_visible()
    expect(page.get_by_test_id("kanban-card-move-to-Needs attention")).to_have_count(0)
    page.wait_for_timeout(_HOLD_MS)
    move_to_done.tap()

    expect(_card(page, project_board.failed_title)).to_have_count(0)
    page.wait_for_timeout(_HOLD_MS)
    page.get_by_test_id("kanban-lane-tab-Done").tap()
    expect(_card(page, project_board.failed_title, column="Done")).to_be_visible()
    assert _placements(page)[project_board.failed_id]["lane"] == "Done"
    page.wait_for_timeout(_HOLD_MS * 2)
