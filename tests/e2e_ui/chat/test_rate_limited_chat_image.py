"""A chat image whose download is rate limited loads by itself once the limit lifts.

A user message carries an uploaded image. Its download
(``GET …/resources/files/{id}/content``) is refused with ``429, Retry-After: 1``
for a few seconds from the first refusal, then let through. The image must paint
without a reload, and the page must not hammer the download while the limit lasts.
Everything else is the real server and runner, with the built web app.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Route

from omnigent.entities import MessageData, NewConversationItem
from tests.e2e_ui.conftest import seed_committed_items

_IMAGE = Path(__file__).resolve().parents[2] / "resources" / "test_image.png"
# How long the limiter refuses the image, from its first refusal.
_LIMIT_S = 10.0
# The scenario's observation deadline: the limit, the page's backoff after it, and the load.
_PAINTS_WITHIN_S = 45.0
_REFUSAL = {
    "status": 429,
    "headers": {"Content-Type": "application/json", "Retry-After": "1"},
    "body": json.dumps({"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."}),
}


def _seed_image_message(base_url: str, session_id: str) -> str:
    """Upload the test image and persist a user message carrying it; return its file id."""
    resp = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/resources/files",
        files={"file": ("rate-limited.png", _IMAGE.read_bytes(), "image/png")},
        timeout=30.0,
    )
    resp.raise_for_status()
    file_id = str(resp.json()["id"])
    seed_committed_items(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_rate_limited_image",
                data=MessageData(
                    role="user",
                    content=[
                        {"type": "input_text", "text": "Here is the screenshot."},
                        {"type": "input_image", "file_id": file_id},
                    ],
                ),
            )
        ],
    )
    return file_id


def _painted(page: Page, file_id: str) -> bool:
    img = page.locator(f'img[src*="resources/files/{file_id}/content"]')
    if img.count() == 0:
        return False
    state = img.first.evaluate("e => ({complete: e.complete, width: e.naturalWidth})")
    return bool(state["complete"]) and int(state["width"]) > 0


@pytest.mark.timeout(600)
def test_rate_limited_chat_image_loads_on_its_own(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, session_id = seeded_session
    file_id = _seed_image_message(base_url, session_id)
    first: list[float] = []
    refused: list[float] = []
    let_through: list[float] = []

    def limit(route: Route) -> None:
        now = time.monotonic()
        if not first:
            first.append(now)
        if now - first[0] < _LIMIT_S:
            refused.append(round(now - first[0], 1))
            route.fulfill(**_REFUSAL)
            return
        let_through.append(round(now - first[0], 1))
        route.continue_()

    page.route(f"**/resources/files/{file_id}/content*", limit)
    page.goto(f"{base_url}/c/{session_id}")

    # The page's own timer, so its routes keep being served while we wait.
    deadline = time.monotonic() + 60
    while not first and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    assert first, "the image was never requested"
    while not _painted(page, file_id) and time.monotonic() - first[0] < _PAINTS_WITHIN_S:
        page.wait_for_timeout(250)
    summary = f"refused at {refused} s; let through at {let_through} s"
    print(f"\nimage: {summary}")

    assert _painted(page, file_id), f"the image never loaded after the limit lifted ({summary})"
    assert len(refused) <= 8, f"the image was retried without backing off ({summary})"
