"""E2E: the space skill's example page follows its action in a real browser.

The page is published exactly as an agent would upload it (its leading comment lists the
capabilities, collection and action it needs). A viewer presses Summarize; the action waits in
the ledger until a session takes it. This test plays the agent's part through the same HTTP
API the space session uses: it moves the action to running, then to done with a summary. The
page must show each step, re-enable Summarize at the end, and show the outcome again after a
reload.

No LLM runs. Screenshots of the stages are saved for PR evidence when ``SPACE_EXAMPLE_SHOTS``
names a directory.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import FrameLocator, Page, expect

from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR
from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

EXAMPLE_PAGE = FRAMEWORK_SKILLS_DIR / "space" / "references" / "example-page.html"
COLLECTIONS = {
    "ideas": {
        "type": "object",
        "required": ["title"],
        "additionalProperties": False,
        "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 200}},
    }
}
SUMMARIZE = {
    "name": "summarize",
    "description": "Summarize the ideas; put the summary on the action.",
}
SUMMARY = "Two ideas share a theme: faster feedback."
_UI_MS = 20_000
_SHOTS = os.environ.get("SPACE_EXAMPLE_SHOTS")


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run a server with ``OMNIGENT_FEATURES=spaces`` and yield its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("space_example_server"),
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


def _published_example(base: str) -> str:
    """Create a space and publish the example page with its declarations."""
    space_id = httpx.post(f"{base}/v1/spaces", json={"name": "Ideas"}, timeout=10.0).json()["id"]
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={
            "html": EXAMPLE_PAGE.read_text(),
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": COLLECTIONS,
            "actions": [SUMMARIZE],
        },
        timeout=10.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=10.0,
    )
    published.raise_for_status()
    return space_id


def _seed_idea(base: str, space_id: str, title: str) -> None:
    content = httpx.get(f"{base}/v1/spaces/{space_id}/content", timeout=10.0).json()
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": f"seed-{uuid.uuid4().hex}",
            "revision_id": content["revision_id"],
            "method": "data.v1.create",
            "params": {
                "collection": "ideas",
                "value": {"title": title},
                "operation_id": f"seed-{uuid.uuid4().hex}",
            },
        },
        timeout=10.0,
    )
    resp.raise_for_status()


def _latest_action(base: str, space_id: str) -> dict:
    items = httpx.get(f"{base}/v1/spaces/{space_id}/actions", timeout=10.0).json()["items"]
    assert items, "the request did not reach the action ledger"
    return items[-1]


def _agent_moves(base: str, space_id: str, action_id: str, **changes: str) -> None:
    """Record one step of the session's work, as the space session would."""
    current = next(
        item
        for item in httpx.get(f"{base}/v1/spaces/{space_id}/actions", timeout=10.0).json()["items"]
        if item["id"] == action_id
    )
    resp = httpx.patch(
        f"{base}/v1/spaces/{space_id}/actions/{action_id}",
        json={
            "if_version": current["version"],
            "operation_id": f"agent-{action_id}-{changes.get('state', 'step')}",
            **changes,
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.text


def _status(frame: FrameLocator):
    return frame.locator("#status")


def _shot(page: Page, name: str) -> None:
    """Save a stage for the PR, with the session prompt that a host-less viewer sees closed."""
    if _SHOTS:
        Path(_SHOTS).mkdir(parents=True, exist_ok=True)
        page.keyboard.press("Escape")
        page.screenshot(path=str(Path(_SHOTS) / f"{name}.png"))


@pytest.mark.timeout(240)
def test_the_example_page_shows_its_action_from_request_to_done_and_after_reload(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id = _published_example(base)
    _seed_idea(base, space_id, "Shorter review loops")
    _seed_idea(base, space_id, "Faster feedback")

    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]")
    expect(frame.get_by_text("Faster feedback").first).to_be_visible(timeout=_UI_MS)

    frame.get_by_role("button", name="Summarize").click()
    expect(frame.get_by_role("button", name="Summarize")).to_be_disabled(timeout=_UI_MS)
    poll_until(
        lambda: bool(
            httpx.get(f"{base}/v1/spaces/{space_id}/actions", timeout=10.0).json()["items"]
        ),
        timeout_s=30.0,
    )
    action_id = _latest_action(base, space_id)["id"]
    _shot(page, "1-requested")

    _agent_moves(base, space_id, action_id, state="running")
    expect(_status(frame)).to_have_text(re.compile(r"running…|queued…|pending…"), timeout=_UI_MS)
    _agent_moves(base, space_id, action_id, state="done", summary=SUMMARY)
    expect(_status(frame)).to_have_text(f"done: {SUMMARY}", timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Summarize")).to_be_enabled(timeout=_UI_MS)
    _shot(page, "2-done")

    page.reload()
    frame = page.frame_locator("iframe[sandbox]")
    expect(_status(frame)).to_have_text(f"done: {SUMMARY}", timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Summarize")).to_be_enabled(timeout=_UI_MS)
    _shot(page, "3-reloaded")
