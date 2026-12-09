"""Browser e2e for the project board's Settings switch that cards nested sessions.

A project holds one session family: a head and three nested sessions, one
failed, one running and one idle. By default the board shows the family as one
card in its most urgent member's lane. Turning on **Cards for nested sessions**
in Settings gives each session its own card in the lane for its own status;
turning it off groups the family again.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_NESTED_CARDS_STORAGE_KEY = "omnigent:project-kanban-nested-cards"
# Long enough for a viewer of the recording to read each state.
_HOLD_MS = 1500
_VIEWPORT = {"width": 1440, "height": 900}


@pytest.fixture
def browser_context_args(browser_context_args: dict[str, Any]) -> dict[str, Any]:
    """Show all five lanes, and record them at full size when recording is on."""
    return {**browser_context_args, "viewport": _VIEWPORT, "record_video_size": _VIEWPORT}


@dataclass(frozen=True)
class _ProjectFamily:
    base_url: str
    project_name: str
    head_title: str
    failed_title: str
    running_title: str
    idle_title: str


def _publish_status(base_url: str, session_id: str, status: str) -> None:
    """Report a session status the way a native harness forwarder does."""
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": status, "response_id": f"turn_{status}"},
        },
        timeout=10.0,
    ).raise_for_status()


@pytest.fixture
def project_family(live_server: str) -> Iterator[_ProjectFamily]:
    """A project whose one family has a failed, a running and an idle nested session."""
    uniq = uuid.uuid4().hex[:6]
    project_name = f"Review PRs {uniq}"
    project = httpx.post(f"{live_server}/v1/projects", json={"name": project_name}, timeout=10.0)
    project.raise_for_status()
    project_id = project.json()["id"]
    created = post_session_bundle(
        httpx.post, f"{live_server}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    created.raise_for_status()
    head_id = created.json()["session_id"]
    session_ids = [head_id]
    family = _ProjectFamily(
        base_url=live_server,
        project_name=project_name,
        head_title="Review open PRs",
        failed_title="Review PR 101",
        running_title="Review PR 102",
        idle_title="Review PR 103",
    )
    try:
        httpx.patch(
            f"{live_server}/v1/sessions/{head_id}",
            json={"title": family.head_title, "project_id": project_id},
            timeout=10.0,
        ).raise_for_status()
        agent_id = httpx.get(f"{live_server}/v1/sessions/{head_id}", timeout=10.0).json()[
            "agent_id"
        ]
        for title in (family.idle_title, family.running_title, family.failed_title):
            nested = httpx.post(
                f"{live_server}/v1/sessions",
                json={"agent_id": agent_id, "sibling_source_id": head_id},
                timeout=30.0,
            )
            assert nested.status_code == 201, nested.text
            nested_id = nested.json()["id"]
            session_ids.append(nested_id)
            httpx.patch(
                f"{live_server}/v1/sessions/{nested_id}", json={"title": title}, timeout=10.0
            ).raise_for_status()
        _head_id, _idle_id, running_id, failed_id = session_ids
        _publish_status(live_server, running_id, "running")
        _publish_status(live_server, failed_id, "running")
        _publish_status(live_server, failed_id, "failed")
        yield family
    finally:
        for session_id in reversed(session_ids):
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        with contextlib.suppress(httpx.HTTPError):
            httpx.delete(f"{live_server}/v1/projects/{project_id}", timeout=10.0)


def _lane(page: Page, column: str) -> Locator:
    return page.get_by_test_id(f"kanban-column-{column}")


def _cards(page: Page, title: str, *, column: str | None = None) -> Locator:
    """Board cards titled *title*; a nested card's family line alone doesn't match."""
    scope = _lane(page, column) if column else page.get_by_test_id("project-kanban-board")
    return scope.get_by_test_id("kanban-card").filter(has=page.get_by_text(title, exact=True))


def _set_nested_cards(page: Page, *, enabled: bool) -> None:
    """Flip Settings → General → Cards for nested sessions, then go back to the board."""
    page.get_by_role("link", name="Settings", exact=True).click()
    page.get_by_test_id("settings-nav-general").click()
    toggle = page.get_by_role("switch", name="Cards for nested sessions", exact=True)
    toggle.scroll_into_view_if_needed(timeout=20_000)
    expect(toggle).to_have_attribute("aria-checked", "false" if enabled else "true")
    page.wait_for_timeout(_HOLD_MS)
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true" if enabled else "false")
    page.wait_for_timeout(_HOLD_MS)
    page.get_by_role("link", name="Back", exact=True).click()


def _expect_grouped(page: Page, family: _ProjectFamily) -> None:
    """The whole family is one card in Needs attention, summarizing its nested sessions."""
    card = _cards(page, family.head_title, column="Needs attention")
    expect(card).to_be_visible(timeout=30_000)
    expect(card.get_by_test_id("kanban-card-nested")).to_have_text("3 nested")
    expect(card.get_by_test_id("kanban-card-nested-attention")).to_have_text("1 failed")
    for title in (family.failed_title, family.running_title, family.idle_title):
        expect(_cards(page, title)).to_have_count(0)


def _expect_carded(page: Page, family: _ProjectFamily) -> None:
    """Each session has its own card in the lane for its own status."""
    placements = [
        ("Needs attention", family.failed_title),
        ("Working", family.running_title),
        ("Done", family.head_title),
        ("Done", family.idle_title),
    ]
    for column, title in placements:
        expect(_cards(page, title, column=column)).to_be_visible(timeout=30_000)
    for title in (family.failed_title, family.running_title, family.idle_title):
        nested_card = _cards(page, title)
        expect(nested_card).to_have_count(1)
        expect(nested_card.get_by_test_id("kanban-card-family-head")).to_have_text(
            f"Nested in {family.head_title}"
        )
    head_card = _cards(page, family.head_title, column="Done")
    expect(head_card.get_by_test_id("kanban-card-nested")).to_have_count(0)
    expect(head_card.get_by_test_id("kanban-card-family-head")).to_have_count(0)


def test_settings_switch_gives_nested_sessions_their_own_cards(
    request: pytest.FixtureRequest, project_family: _ProjectFamily
) -> None:
    """CUJ-1: turning the switch on files every nested session in its own lane."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{project_family.base_url}/projects/{project_family.project_name}")
    _expect_grouped(page, project_family)
    page.wait_for_timeout(_HOLD_MS)

    _set_nested_cards(page, enabled=True)

    _expect_carded(page, project_family)
    assert page.evaluate(f"localStorage.getItem({_NESTED_CARDS_STORAGE_KEY!r})") == "true"
    page.wait_for_timeout(_HOLD_MS * 2)


def test_turning_the_switch_off_groups_the_family_again(
    request: pytest.FixtureRequest, project_family: _ProjectFamily
) -> None:
    """CUJ-2: with the switch already on, turning it off returns to one card per family."""
    page: Page = request.getfixturevalue("page")
    # Seed the earlier choice once; later navigations keep whatever Settings writes.
    page.add_init_script(
        f"""
        if (!sessionStorage.getItem("nested-cards-seeded")) {{
          localStorage.setItem({_NESTED_CARDS_STORAGE_KEY!r}, "true");
          sessionStorage.setItem("nested-cards-seeded", "1");
        }}
        """
    )
    page.goto(f"{project_family.base_url}/projects/{project_family.project_name}")
    _expect_carded(page, project_family)
    page.wait_for_timeout(_HOLD_MS)

    _set_nested_cards(page, enabled=False)

    _expect_grouped(page, project_family)
    assert page.evaluate(f"localStorage.getItem({_NESTED_CARDS_STORAGE_KEY!r})") is None
    page.wait_for_timeout(_HOLD_MS * 2)
