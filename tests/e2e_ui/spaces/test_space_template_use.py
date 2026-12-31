"""E2E: the owner publishes a template draft, and its link makes a named space without sample data.

The template is made through the API: a space created as a template, with one unpublished page and
one sample record. The owner sees the draft banner on the space, confirms the sample data is made
up, and publishes. The template's link then makes a space with the name the viewer types, without
the sample records, and the viewer lands on the Spaces list. No LLM or host runs.
"""

from __future__ import annotations

import re
import time

import httpx
from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import PAGE_HTML

_UI_MS = 20_000
_SAMPLE_LESSON = {"id": "lesson-1", "value": {"title": "Sample lesson"}}


def _template_draft(base: str, name: str) -> str:
    """A template space whose one revision is unpublished, with a sample lesson; returns its ID."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name, "as_template": True}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={
            "html": PAGE_HTML,
            "sdk_version": 1,
            "capabilities": ["data.read"],
            "collections": {"lessons": {"type": "object"}},
            "collection_defaults": {"lessons": [_SAMPLE_LESSON]},
        },
        timeout=15.0,
    )
    revision.raise_for_status()
    return space_id


def _spaces(base: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/spaces", timeout=10.0)
    resp.raise_for_status()
    return resp.json()["items"]


def _space(base: str, space_id: str) -> dict:
    resp = httpx.get(f"{base}/v1/spaces/{space_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json()


def _lesson_count(base: str, space_id: str) -> int:
    """How many lessons the space's published page holds, read through its data bridge."""
    space = _space(base, space_id)
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": "template-use-probe",
            "revision_id": space["published_revision"],
            "method": "data.v1.list",
            "params": {"collection": "lessons"},
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    return len(resp.json()["result"]["items"])


def test_owner_publishes_a_template_draft_and_its_link_makes_a_named_space(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    template_name = f"Course {time.time_ns() % 1_000_000}"
    made_name = f"My {template_name}"
    space_id = _template_draft(base, template_name)

    # The owner sees the draft on its space and publishes it once the sample data is confirmed.
    page.goto(f"{base}/space/{space_id}", wait_until="load")
    banner = page.get_by_role("region", name="Template draft")
    expect(banner).to_be_visible(timeout=_UI_MS)
    banner.get_by_role("button", name="Publish template").click()
    dialog = page.get_by_role("dialog", name="Publish this template?")
    dialog.get_by_role("checkbox", name="The sample data is made up. I checked it.").click()
    dialog.get_by_role("button", name="Publish template").click()
    # The open dialog hides the banner from role queries; it closes once the draft is published.
    expect(dialog).to_be_hidden(timeout=_UI_MS)
    expect(banner).to_be_hidden(timeout=_UI_MS)
    published = _space(base, space_id)
    assert published["published_revision"] is not None
    assert published["pending_revision_id"] is None

    # Anyone with the link makes a space of their own from the published template.
    page.goto(f"{base}/space/template/{published['template_id']}", wait_until="load")
    name = page.get_by_role("textbox", name="Name")
    expect(name).to_have_value(template_name, timeout=_UI_MS)
    name.fill(made_name)
    page.get_by_role("checkbox", name="Start with sample data").click()
    page.get_by_role("checkbox", name="Start the space’s session now").click()
    page.get_by_role("button", name="Use this template").click()

    # Without the session, the viewer lands on the Spaces list, where the new space waits.
    expect(page).to_have_url(re.compile(r"/space$"), timeout=_UI_MS)
    [made] = [item for item in _spaces(base) if item["name"] == made_name]
    assert made["permissions"]["publish"] is True
    assert _lesson_count(base, made["id"]) == 0, "the new space started with sample data"
