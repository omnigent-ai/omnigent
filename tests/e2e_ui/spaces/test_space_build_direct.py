"""E2E: Build in New space starts the session that builds the space, with no stop in New session.

The dialog chooses where the session runs and its agent, and Build creates the space, starts the
session and opens it with the space beside it. Runs on a dedicated server with the spaces feature
on. No host or LLM runs: the host list and the session create are answered by the test, the
create with a real session, so the space link and the first message go to the real server.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import httpx
from playwright.sync_api import Page, Route, expect

from tests.e2e_ui.spaces.space_setup import session, shown_in

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 900}
_DESCRIPTION = "A reading list with notes"
_HOST_ID = "host_e2e"
_WORKSPACE = "/home/e2e/reading-list"


def _fulfill_json(route: Route, payload: object) -> None:
    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))


def _spaces(base: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/spaces", timeout=10.0)
    resp.raise_for_status()
    return resp.json()["items"]


def stub_one_online_host(page: Page) -> None:
    """Answers the host list with one online host the viewer last used ``_WORKSPACE`` on."""
    recent = json.dumps({_HOST_ID: [_WORKSPACE]})
    page.add_init_script(
        f"localStorage.setItem('omnigent:recent-workspaces', {json.dumps(recent)});"
    )
    page.route(
        lambda url: urlparse(url).path == "/v1/hosts",
        lambda route: _fulfill_json(
            route,
            {
                "hosts": [
                    {"host_id": _HOST_ID, "name": "e2e-host", "owner": "e2e", "status": "online"}
                ]
            },
        ),
    )
    page.route(
        re.compile(r"/v1/hosts/[^/]+/filesystem"),
        lambda route: _fulfill_json(route, {"object": "list", "data": [], "has_more": False}),
    )


def answer_session_create(page: Page, base: str, session_id: str) -> list[dict]:
    """Answers the dialog's session create with *session_id*'s session; returns the requests."""
    wire = httpx.get(f"{base}/v1/sessions/{session_id}", timeout=10.0)
    wire.raise_for_status()
    creates: list[dict] = []

    def create(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        creates.append(route.request.post_data_json)
        _fulfill_json(route, wire.json())

    page.route(lambda url: urlparse(url).path == "/v1/sessions", create)
    return creates


def build_from_new_space(page: Page, base: str, description: str) -> None:
    """Opens New space, describes the space and presses Build with what its pickers start on."""
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    dialog = page.get_by_role("dialog", name="New space")
    dialog.get_by_role("textbox", name="Describe the space").fill(description)
    # The composer's pickers start on the online host, its last directory and an agent.
    expect(dialog.get_by_test_id("space-build-host")).to_have_accessible_name(
        "Host: e2e-host, Online", timeout=_UI_MS
    )
    expect(dialog.get_by_test_id("space-build-workspace")).to_have_accessible_name(
        f"Working directory: {_WORKSPACE}", timeout=_UI_MS
    )
    expect(dialog.get_by_test_id("new-chat-landing-agent-select")).to_be_enabled(timeout=_UI_MS)
    dialog.get_by_role("button", name="Build").click()


def test_build_starts_the_session_and_opens_it_with_the_space_beside_it(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    session_id = session(base)
    page.set_viewport_size(_DESKTOP)
    stub_one_online_host(page)
    creates = answer_session_create(page, base, session_id)

    with page.expect_request(
        lambda request: (
            request.method == "POST"
            and f"/v1/sessions/{session_id}/" in request.url
            and _DESCRIPTION in (request.post_data or "")
        ),
        timeout=_UI_MS,
    ) as first_message:
        build_from_new_space(page, base, _DESCRIPTION)

    # Straight to the session: New session and its composer never show.
    expect(page).to_have_url(re.compile(rf"/c/{session_id}(\?|$)"), timeout=_UI_MS)
    [create] = creates
    assert create["host_id"] == _HOST_ID
    assert create["workspace"] == _WORKSPACE
    assert create["agent_id"]
    # The build message goes to the session as its first message, naming the new space.
    [space] = [item for item in _spaces(base) if item["name"] == _DESCRIPTION]
    assert f"space_id {space['id']}" in (first_message.value.post_data or "")
    # No runner is bound here, so the server turns the message away; that it was sent is the
    # dialog's part.
    # The space shows beside the session, which is where its actions go.
    assert shown_in(base, session_id) == [space["id"]]
    expect(page.locator('[data-testid="space-rail-tab"]')).to_have_count(1, timeout=_UI_MS)
