"""E2E: an unbuilt space is the viewer's draft, and leaving New session keeps it.

Build from New space creates the space before its build message is sent. Leaving the composer
in the app (the Spaces sidebar link) or reloading the page must keep that space: the space
list shows it as a draft, and Discard asks first and removes it. Runs on a dedicated server
with the spaces feature on; no LLM or host runs, so the build is never sent.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until

_DESCRIPTION = "Watch our checkout error rate"
_UI_MS = 20_000


def _spaces(base: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/spaces", timeout=10.0)
    resp.raise_for_status()
    return resp.json()["items"]


# Drafts and restore need a server from this release on.
@pytest.mark.min_server_version("0.25.0")
def test_an_unbuilt_space_survives_leaving_and_reloading_until_it_is_discarded(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    dialog = page.get_by_role("dialog", name="New space")
    dialog.get_by_role("textbox", name="Describe the space").fill(_DESCRIPTION)
    dialog.get_by_role("button", name="Build").click()
    poll_until(lambda: any(item.get("draft") for item in _spaces(base)), timeout_s=30.0)
    [space] = _spaces(base)
    name = space["name"]
    row = page.get_by_test_id("spaces-list").get_by_test_id("space-row")
    # Build opens New session only after its create returns, which can be after the
    # server already lists the draft; leaving earlier is undone by that navigation.
    expect(page.get_by_test_id("space-new-session-panel")).to_be_visible(timeout=_UI_MS)

    # Leaving New session in the app keeps the space: it is still there, as a draft.
    page.get_by_test_id("spaces-nav").click()
    expect(row).to_contain_text("Draft · not built yet", timeout=_UI_MS)
    assert [item["id"] for item in _spaces(base)] == [space["id"]]

    # So does a reload, which the list reads from the server.
    page.reload()
    expect(page.get_by_role("button", name=f"Resume building {name}")).to_be_visible(
        timeout=_UI_MS
    )

    # Discard asks first, says it can't be undone, and removes the draft.
    page.get_by_role("button", name=f"Actions for {name}").click()
    page.get_by_role("menuitem", name="Discard draft").click()
    confirm = page.get_by_role("dialog", name="Discard draft?")
    expect(confirm).to_contain_text("This can’t be undone.")
    confirm.get_by_role("button", name="Discard draft").click()
    expect(page.get_by_role("button", name=f"Resume building {name}")).to_have_count(
        0, timeout=_UI_MS
    )
    poll_until(lambda: not _spaces(base), timeout_s=30.0)
