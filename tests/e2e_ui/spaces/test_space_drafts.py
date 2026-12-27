"""E2E: an unbuilt space is the viewer's draft, and leaving New session keeps it.

A space described but not built yet (its session never started) stays in the space list as a
draft. Resume building opens New session with its build message; leaving the composer in the
app (the Spaces sidebar link) or reloading the page must keep that space, and Discard asks
first and removes it. Runs on a dedicated server with the spaces feature on; no LLM or host
runs, so the build is never sent.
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
    # A space described in New space whose session never started: the viewer's draft.
    created = httpx.post(
        f"{base}/v1/spaces",
        json={"name": "Checkout errors", "description": _DESCRIPTION},
        timeout=10.0,
    )
    created.raise_for_status()
    [space] = _spaces(base)
    assert space["draft"]
    name = space["name"]
    page.goto(f"{base}/space")
    row = page.get_by_test_id("spaces-list").get_by_test_id("space-row")
    page.get_by_role("button", name=f"Resume building {name}").click()
    # New session holds its build message, with the space beside the composer.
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
