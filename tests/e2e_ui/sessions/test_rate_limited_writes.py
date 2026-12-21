"""E2E: a user's change the rate limiter refuses (HTTP 429) goes through on its own once it lifts.

A rate limiter answers the write with 429 before the server sees it, so the
change wasn't made and sending it again can't apply it twice. The page should
send it again on its own, paced by the limiter, and the change should land with
no second click and no failure message.

Five actions cover the ways the app sends writes: renaming a session from the
chat header (a mutation hook), saving the title instructions in Settings (a
direct call), uploading a message's attachment (an upload with progress),
approving a tool call the agent is blocked on (a direct call) and deleting a
project, whose ticket-cleanup preview must go through before the delete is sent.
The limiter's answer is the platform proxy's shape: ``Retry-After: 1`` and an
``error_code`` body. Everything else is the real server.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

_TIMEOUT_MS = 30_000
_IMAGE = Path(__file__).resolve().parents[2] / "resources" / "test_image.png"
_PLATFORM_LIMIT = {
    "headers": {"Retry-After": "1"},
    "body": {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."},
}
# A limit that lifts near the end of the minute a write waits out: the doubling backoff's
# next wait would usually end past the minute by then, so only a last try at the budget's
# edge (59 s after the first refusal) comes after it.
_SUSTAINED_LIMIT_S = 55.0


def _throttle(
    page: Page, url_glob: str, method: str, refusals: int
) -> tuple[list[str], list[str]]:
    """Answer the first ``refusals`` ``method`` requests to ``url_glob`` with the platform's 429.

    :returns: URLs of the refused requests and of those passed to the server.
    """
    refused: list[str] = []
    delivered: list[str] = []

    def handle(route: Route) -> None:
        if route.request.method != method:
            route.continue_()
            return
        if len(refused) < refusals:
            refused.append(route.request.url)
            route.fulfill(
                status=429,
                headers={"Content-Type": "application/json", **_PLATFORM_LIMIT["headers"]},
                body=json.dumps(_PLATFORM_LIMIT["body"]),
            )
            return
        delivered.append(route.request.url)
        route.continue_()

    page.route(url_glob, handle)
    return refused, delivered


def _throttle_for(
    page: Page, url_glob: str, method: str, seconds: float
) -> tuple[list[float], list[str]]:
    """Answer ``method`` requests to ``url_glob`` with the platform's 429 for ``seconds``.

    The limit starts at the first such request.

    :returns: When each refused request came, in seconds after the first, and the URLs
        of those passed to the server.
    """
    refused: list[float] = []
    delivered: list[str] = []
    started: list[float] = []

    def handle(route: Route) -> None:
        if route.request.method != method:
            route.continue_()
            return
        now = time.monotonic()
        if not started:
            started.append(now)
        if now - started[0] >= seconds:
            delivered.append(route.request.url)
            route.continue_()
            return
        refused.append(round(now - started[0], 2))
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **_PLATFORM_LIMIT["headers"]},
            body=json.dumps(_PLATFORM_LIMIT["body"]),
        )

    page.route(url_glob, handle)
    return refused, delivered


def _wait_for(page: Page, check: Callable[[], bool], timeout_s: float) -> bool:
    """Wait for ``check``, through Playwright so the route handlers keep answering."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        page.wait_for_timeout(250)
    return check()


def test_rate_limited_rename_goes_through_on_its_own(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Renaming from the chat header, refused twice: the new name lands with no second try."""
    base_url, session_id = seeded_session
    new_title = f"renamed-under-limit-{uuid4().hex[:6]}"
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_role("button", name="Conversation actions").last).to_be_visible(
        timeout=_TIMEOUT_MS
    )
    refused, delivered = _throttle(page, f"**/v1/sessions/{session_id}", "PATCH", refusals=2)

    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(new_title)
    title_box.press("Enter")

    failures: list[str] = []

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    if not _wait_for(page, lambda: server_title() == new_title, timeout_s=30):
        failures.append(
            f"the new name landed on the server with no second try: title is {server_title()!r}"
        )
    if len(refused) != 2:
        failures.append(f"the limiter refused two renames: saw {len(refused)}")
    if len(delivered) != 1:
        failures.append(f"exactly one rename reached the server: saw {len(delivered)}")
    if page.get_by_text(re.compile(r"Couldn.t rename", re.IGNORECASE)).count():
        failures.append("a rename failure message showed")
    assert not failures, "rate-limited rename:\n" + "\n".join(failures)


@pytest.mark.timeout(240)
def test_rate_limited_rename_lands_after_a_sustained_platform_limit(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Renaming under the platform's ``Retry-After: 1`` for 55 s: the name still lands.

    The retries reach through the minute's budget, with a last one at its edge, so no
    second try and no failure message.
    """
    base_url, session_id = seeded_session
    new_title = f"renamed-after-long-limit-{uuid4().hex[:6]}"
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_role("button", name="Conversation actions").last).to_be_visible(
        timeout=_TIMEOUT_MS
    )
    refused, delivered = _throttle_for(
        page, f"**/v1/sessions/{session_id}", "PATCH", _SUSTAINED_LIMIT_S
    )

    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(new_title)
    title_box.press("Enter")

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    landed = _wait_for(page, lambda: server_title() == new_title, timeout_s=90)
    # Positive evidence: the rename reached the limiter and was refused.
    assert refused, "the limiter never saw the rename"

    failures: list[str] = []
    if not landed:
        failures.append(
            f"the new name landed after the {_SUSTAINED_LIMIT_S:.0f} s limit lifted, with no "
            f"second try: title is {server_title()!r}; renames refused at {refused} s"
        )
    if len(delivered) != 1:
        failures.append(f"exactly one rename reached the server: saw {len(delivered)}")
    gaps = [later - earlier for earlier, later in itertools.pairwise(refused)]
    if gaps and min(gaps) < 0.9:
        failures.append(f"each retry waited at least Retry-After (1 s): gaps {gaps}")
    if page.get_by_text(re.compile(r"Couldn.t rename", re.IGNORECASE)).count():
        failures.append("a rename failure message showed")
    assert not failures, "rename under a sustained limit:\n" + "\n".join(failures)


def test_rate_limited_title_instructions_save_goes_through_on_its_own(
    page: Page, live_server: str, clean_title_instructions: None
) -> None:
    """Saving the title instructions, refused twice: they are saved with no second try."""
    base_url = live_server
    instructions = f"Keep titles short ({uuid4().hex[:6]})."
    page.goto(f"{base_url}/settings")
    box = page.get_by_role("textbox", name="Title instructions")
    expect(box).to_be_visible(timeout=_TIMEOUT_MS)
    refused, delivered = _throttle(
        page, "**/v1/settings/session-title-instructions", "PUT", refusals=2
    )

    box.fill(instructions)
    page.get_by_role("button", name="Save title instructions").click()

    failures: list[str] = []

    def saved() -> str | None:
        return (
            httpx.get(f"{base_url}/v1/settings/session-title-instructions", timeout=10.0)
            .json()
            .get("instructions")
        )

    if not _wait_for(page, lambda: saved() == instructions, timeout_s=30):
        failures.append(f"the instructions were saved with no second try: saved is {saved()!r}")
    if len(refused) != 2:
        failures.append(f"the limiter refused two saves: saw {len(refused)}")
    if len(delivered) != 1:
        failures.append(f"exactly one save reached the server: saw {len(delivered)}")
    assert not failures, "rate-limited title instructions:\n" + "\n".join(failures)


def test_rate_limited_attachment_upload_goes_through_on_its_own(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Sending an image whose upload is refused twice: it is sent with no second try."""
    base_url, session_id = seeded_session
    text = f"upload-under-limit-{uuid4().hex[:6]}"
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
    refused, delivered = _throttle(
        page, f"**/v1/sessions/{session_id}/resources/files", "POST", refusals=2
    )

    page.locator('input[type="file"][accept*="image/"]').set_input_files(str(_IMAGE))
    expect(page.get_by_role("button", name=f"Remove {_IMAGE.name}")).to_be_visible(timeout=10_000)
    composer.fill(text)
    page.get_by_role("button", name="Send", exact=True).click()

    failures: list[str] = []

    def stored_files() -> int:
        listing = httpx.get(
            f"{base_url}/v1/sessions/{session_id}/resources/files", timeout=10.0
        ).json()
        return len(listing["data"])

    if not _wait_for(page, lambda: stored_files() == 1, timeout_s=30):
        failures.append(f"the image was uploaded with no second try: {stored_files()} stored")
    sent = page.locator('[data-testid="message-bubble"][data-role="user"]').filter(has_text=text)
    if not _wait_for(page, lambda: sent.locator("img").count() > 0, timeout_s=15):
        failures.append("the message was sent with its image")
    if len(refused) != 2:
        failures.append(f"the limiter refused two uploads: saw {len(refused)}")
    if len(delivered) != 1:
        failures.append(f"exactly one upload reached the server: saw {len(delivered)}")
    assert not failures, "rate-limited attachment upload:\n" + "\n".join(failures)


def _pending_elicitations(base_url: str, session_id: str) -> list[dict]:
    """The prompts the session's agent is blocked on, from the server's snapshot."""
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("pending_elicitations") or []


def test_rate_limited_approval_goes_through_on_its_own(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Approving a blocked tool call, refused twice: the agent is unblocked with no 2nd click."""
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_label("Message the agent")).to_be_visible(timeout=_TIMEOUT_MS)

    # The agent asks to run a gated command; the hook call stays open until answered.
    hook: dict = {}

    def ask() -> None:
        try:
            hook["response"] = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
                json={"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/old-build"}},
                timeout=120.0,
            )
        except Exception as exc:  # reported below
            hook["error"] = exc

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    card = page.locator('[data-testid="approval-card"][data-state="pending"]').first
    expect(card).to_be_visible(timeout=_TIMEOUT_MS)
    refused, delivered = _throttle(
        page, f"**/v1/sessions/{session_id}/elicitations/*/resolve", "POST", refusals=2
    )

    card.get_by_role("button", name="Approve", exact=True).click()

    failures: list[str] = []
    try:
        if not _wait_for(page, lambda: not asking.is_alive(), timeout_s=30):
            failures.append("the agent got the approval with no second click: it is still blocked")
        elif "error" in hook:
            failures.append(f"the agent's permission request failed: {hook['error']!r}")
        else:
            decision = hook["response"].json()["hookSpecificOutput"]["decision"]
            if decision.get("behavior") != "allow":
                failures.append(f"the agent was told to go ahead: got {decision!r}")
        if len(refused) != 2:
            failures.append(f"the limiter refused two approvals: saw {len(refused)}")
        if len(delivered) != 1:
            failures.append(f"exactly one approval reached the server: saw {len(delivered)}")
    finally:
        # Unblock the agent if the page never did, so the hook call returns.
        for event in _pending_elicitations(base_url, session_id):
            httpx.post(
                f"{base_url}/v1/sessions/{session_id}/elicitations/"
                f"{event['elicitation_id']}/resolve",
                json={"action": "decline"},
                timeout=10.0,
            )
        asking.join(timeout=30)
    assert not failures, "rate-limited approval:\n" + "\n".join(failures)


def test_rate_limited_project_delete_goes_through_on_its_own(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Deleting a project whose ticket-cleanup preview is refused twice: the project is deleted."""
    base_url, session_id = seeded_session
    project = f"Project {uuid4().hex[:6]}"
    page.goto(f"{base_url}/c/{session_id}")
    # Fine-pointer layouts reveal this control only while its header is hovered.
    page.get_by_role("button", name="Projects", exact=True).hover()
    page.get_by_test_id("new-project").click()
    page.get_by_placeholder("Project name…").fill(project)
    page.get_by_test_id("new-project-confirm").click()
    header = page.locator('button[data-slot="context-menu-trigger"]').filter(has_text=project)
    expect(header).to_be_visible(timeout=_TIMEOUT_MS)

    def server_projects() -> list[str]:
        listed = httpx.get(f"{base_url}/v1/projects", timeout=10.0).json()
        return [p["name"] for p in listed.get("data", listed if isinstance(listed, list) else [])]

    assert project in server_projects(), "the project was created on the server"
    refused, delivered = _throttle(
        page, "**/v1/projects/*/tickets:delete-all*", "POST", refusals=2
    )

    header.click(button="right")
    page.get_by_test_id("delete-project").click()
    page.get_by_role("button", name="Delete project").click()

    failures: list[str] = []
    if not _wait_for(page, lambda: project not in server_projects(), timeout_s=30):
        failures.append("the project was deleted on the server with no second try")
    if not _wait_for(page, lambda: header.count() == 0, timeout_s=15):
        failures.append("the project's folder left the sidebar")
    if len(refused) != 2:
        failures.append(f"the limiter refused two cleanup previews: saw {len(refused)}")
    if not delivered:
        failures.append("the cleanup preview reached the server after the refusals")
    if page.get_by_text(re.compile(r"Couldn.t delete", re.IGNORECASE)).count():
        failures.append("a delete failure message showed")
    assert not failures, "rate-limited project delete:\n" + "\n".join(failures)
