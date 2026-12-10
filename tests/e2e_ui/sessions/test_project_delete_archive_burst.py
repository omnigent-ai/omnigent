"""Deleting a large project archives its sessions a few at a time, without usage totals."""

from __future__ import annotations

import time
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import Page, Request, Response, expect

_MEMBERS = 40
# The most archive requests the sidebar may have in flight at once.
_MAX_IN_FLIGHT = 8


def _is_session_patch(request: Request) -> bool:
    path = urlsplit(request.url).path
    return request.method == "PATCH" and path.rsplit("/", 2)[-2] == "sessions"


def test_deleting_a_project_archives_members_in_small_usage_free_batches(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Every member is archived; at most a few requests run at once, none computing usage."""
    base_url, session_id = seeded_session
    agent_id = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json()["agent_id"]
    project = f"Bulk {uuid.uuid4().hex[:6]}"
    created = httpx.post(f"{base_url}/v1/projects", json={"name": project}, timeout=10.0)
    created.raise_for_status()
    project_id = created.json()["id"]
    member_ids = []
    for index in range(_MEMBERS):
        response = httpx.post(
            f"{base_url}/v1/sessions",
            json={"agent_id": agent_id, "project_id": project_id, "title": f"member {index}"},
            timeout=10.0,
        )
        response.raise_for_status()
        member_ids.append(response.json()["id"])

    in_flight = 0
    peak = 0
    patches: list[Request] = []
    answers: list[Response] = []

    def started(request: Request) -> None:
        nonlocal in_flight, peak
        if _is_session_patch(request):
            patches.append(request)
            in_flight += 1
            peak = max(peak, in_flight)

    def ended(request: Request) -> None:
        nonlocal in_flight
        if _is_session_patch(request):
            in_flight -= 1

    def answered(response: Response) -> None:
        if _is_session_patch(response.request):
            answers.append(response)

    page.on("request", started)
    page.on("requestfinished", ended)
    page.on("requestfailed", ended)
    page.on("response", answered)

    page.goto(f"{base_url}/c/{session_id}")
    header = page.locator('button[data-slot="context-menu-trigger"]').filter(has_text=project)
    expect(header).to_be_visible(timeout=30_000)
    header.click(button="right")
    page.get_by_role("menuitem", name="Delete project").click()
    page.get_by_role("dialog").get_by_role("button", name="Delete project").click()
    # Sync Playwright delivers events only inside its own calls, so wait with one.
    deadline = time.monotonic() + 60
    while len(answers) < _MEMBERS or in_flight > 0:
        assert time.monotonic() < deadline, (len(answers), in_flight)
        page.wait_for_timeout(200)
    responses: list[dict[str, Any]] = [answer.json() for answer in answers]
    expect(header).to_have_count(0, timeout=15_000)

    # The real path ran: one archive request per member, and each member is archived.
    archived = {r["id"] for r in responses if r.get("archived") is True}
    assert archived == set(member_ids), (len(archived), len(member_ids))
    assert len(patches) == _MEMBERS, len(patches)
    for member in member_ids:
        row = httpx.get(
            f"{base_url}/v1/sessions/{member}", params={"include_usage": "false"}, timeout=10.0
        ).json()
        assert row["archived"] is True, member

    assert peak <= _MAX_IN_FLIGHT, (
        f"{peak} archive requests in flight at once (limit {_MAX_IN_FLIGHT})"
    )
    queries = {
        request.url: parse_qs(urlsplit(request.url).query).get("include_usage")
        for request in patches
    }
    assert all(value == ["false"] for value in queries.values()), queries
    assert all(r.get("usage_included") is False for r in responses), [
        r.get("usage_included") for r in responses
    ]
