"""E2E: a space the viewer leaves keeps running off screen, and shows as it was when they return.

A real browser is the only place this can be seen: moving a frame without reloading its page
is the browser's doing, and the page's draft and load count live in the frame's own document.
Runs on a dedicated server with the spaces feature on; the space's page is a static one, so no
LLM or host runs. A Factory project's Home shows a space through the same view, on a server
with Factory on too.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from urllib.parse import quote

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT
from tests.e2e_ui.spaces.space_setup import (
    KEPT_PAGE_SPACE,
    STORY,
    is_watch_read,
    kept_page_space,
    parked_space_frames,
    published_space,
    space_frame,
    story,
)

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 800}
_DRAFT_TEXT = "half written thought"
# Longer than the page's change check (3 s) and its watch interval, with time to spare.
_QUIET_MS = 7_000


def test_a_space_left_for_another_page_comes_back_as_it_was_and_asks_nothing_meanwhile(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Kept board {secrets.token_hex(3)}"
    space_id, session_id = kept_page_space(base, name)
    page.set_viewport_size(_DESKTOP)
    polls: list[str] = []
    page.on(
        "request",
        lambda request: (
            polls.append(request.url) if request.url.endswith(f"/{space_id}/rpc") else None
        ),
    )

    def open_from_spaces_list() -> None:
        page.get_by_test_id("spaces-nav").click()
        page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
            has_text=name
        ).get_by_role("button", name=f"Open {name}").click()
        expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)

    page.goto(f"{base}/c/{session_id}")
    # Its watch has read once before the viewer leaves, so the quiet that follows is a poll
    # that was running and stopped.
    with page.expect_response(
        lambda response: response.ok and is_watch_read(response.request, space_id),
        timeout=_UI_MS,
    ):
        open_from_spaces_list()
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    loaded = space_frame(page).locator("#loaded")
    expect(loaded).not_to_be_empty(timeout=_UI_MS)
    first_load = loaded.inner_text()
    space_frame(page).get_by_label("Draft").fill(_DRAFT_TEXT)
    expect(parked_space_frames(page)).to_have_count(0)

    # Another page: the space's frame leaves the screen, still loaded.
    page.get_by_test_id("spaces-nav").click()
    expect(page.get_by_test_id("spaces-list")).to_be_visible(timeout=_UI_MS)
    expect(parked_space_frames(page)).to_have_count(1, timeout=_UI_MS)
    # A poll already on its way may still land; after that the page asks the server nothing.
    page.wait_for_timeout(1_500)  # custom-lint: disable=sleep-then-assert -- settles first
    polls_before = len(polls)
    page.wait_for_timeout(_QUIET_MS)  # custom-lint: disable=sleep-then-assert -- absence
    assert len(polls) == polls_before, polls[polls_before:]

    # Back from the Spaces list: the same page, with the draft, polling again.
    with page.expect_request(
        lambda request: request.url.endswith(f"/{space_id}/rpc"), timeout=_UI_MS
    ):
        open_from_spaces_list()
    expect(space_frame(page).get_by_label("Draft")).to_have_value(_DRAFT_TEXT, timeout=_UI_MS)
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
    expect(parked_space_frames(page)).to_have_count(0)

    # Docked beside its session it is the same page still.
    page.get_by_role("complementary", name="Workspace").get_by_role(
        "button", name="Open session"
    ).click()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(space_frame(page).get_by_label("Draft")).to_have_value(_DRAFT_TEXT, timeout=_UI_MS)
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)


@pytest.fixture(scope="module")
def factory_spaces_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    """A dedicated server with spaces and Factory on; yields its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("factory_spaces_server"),
        env={
            "OMNIGENT_FEATURES": "spaces,factory",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def test_a_factory_project_home_space_comes_back_as_it_was(
    page: Page, factory_spaces_server: str
) -> None:
    base = factory_spaces_server
    token = secrets.token_hex(3)
    space_id = published_space(base, f"Project overview {token}", **KEPT_PAGE_SPACE)
    project_name = f"Launch {token}"
    project = httpx.post(
        f"{base}/v1/projects",
        json={"name": project_name, "config": {"host_type": "managed"}},
        timeout=10.0,
    )
    project.raise_for_status()
    factory = f"{base}/v1/projects/{project.json()['id']}/factory"
    httpx.put(factory, json={"enabled": True}, timeout=10.0).raise_for_status()
    httpx.patch(
        f"{factory}/settings", json={"home_space_id": space_id}, timeout=10.0
    ).raise_for_status()
    page.set_viewport_size(_DESKTOP)

    page.goto(f"{base}/projects/{quote(project_name)}?tab=home")
    home = page.get_by_test_id("factory-home-space")
    expect(home).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    loaded = space_frame(page).locator("#loaded")
    expect(loaded).not_to_be_empty(timeout=_UI_MS)
    first_load = loaded.inner_text()
    space_frame(page).get_by_label("Draft").fill(_DRAFT_TEXT)

    # Another page: the project's Home goes with it, its space's frame kept off screen.
    page.get_by_test_id("spaces-nav").click()
    expect(page.get_by_test_id("spaces-list")).to_be_visible(timeout=_UI_MS)
    expect(home).to_have_count(0)
    expect(parked_space_frames(page)).to_have_count(1, timeout=_UI_MS)

    # Back on the project's Home: the same page, with the draft.
    page.go_back()
    expect(home).to_be_visible(timeout=_UI_MS)
    expect(space_frame(page).get_by_label("Draft")).to_have_value(_DRAFT_TEXT, timeout=_UI_MS)
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
    expect(parked_space_frames(page)).to_have_count(0)
