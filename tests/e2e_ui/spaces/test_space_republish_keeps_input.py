"""E2E: real iframe focus preserves a draft across server republish until Reload."""

from __future__ import annotations

import httpx
from playwright.sync_api import FrameLocator, Page, expect

_DRAFT_TEXT = "half written thought"
_UI_MS = 20_000
# An idle page sees a published version on its change check, every 30 s (with jitter).
_NOTICE_MS = 45_000


def _page_html(version: str) -> str:
    return f"""<!doctype html><html><body>
<p id="version">{version}</p>
<input id="draft" aria-label="Draft">
<script>
window.omnigent.connect().then(function (client) {{
  client.data.collection("notes").watch(function () {{}}, {{ intervalMs: 1000 }});
}});
</script></body></html>"""


def _space_frame(page: Page) -> FrameLocator:
    """The space's own document: the host document's frame holds it."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")


def _create_space(base: str, html: str) -> str:
    with httpx.Client(base_url=base, timeout=30.0, trust_env=False) as client:
        space = client.post("/v1/spaces", json={"name": "Republish space"})
        space.raise_for_status()
        space_id = space.json()["id"]
        _publish(client, space_id, html, if_version=space.json()["version"])
    return space_id


def _publish(client: httpx.Client, space_id: str, html: str, if_version: str) -> None:
    revision = client.post(
        f"/v1/spaces/{space_id}/revisions",
        json={
            "html": html,
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": {"notes": {}},
        },
    )
    revision.raise_for_status()
    published = client.post(
        f"/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": if_version},
    )
    assert published.status_code == 200, published.text


def test_publishing_a_newer_version_keeps_the_draft_until_the_viewer_reloads(
    page: Page, spaces_server: str
) -> None:
    space_id = _create_space(spaces_server, _page_html("version one"))
    page.goto(f"{spaces_server}/space/{space_id}")
    frame = _space_frame(page)
    draft = frame.get_by_label("Draft")
    draft.fill(_DRAFT_TEXT)

    with httpx.Client(base_url=spaces_server, timeout=30.0, trust_env=False) as client:
        current = client.get(f"/v1/spaces/{space_id}").json()
        _publish(client, space_id, _page_html("version two"), if_version=current["version"])

    expect(page.get_by_text("New version available.")).to_be_visible(timeout=_NOTICE_MS)
    # The page keeps the version on screen, and the draft is still there after the notice.
    page.wait_for_timeout(3_000)
    expect(draft).to_have_value(_DRAFT_TEXT)
    expect(frame.locator("#version")).to_have_text("version one")

    page.get_by_role("button", name="Reload").click()
    expect(_space_frame(page).locator("#version")).to_have_text("version two", timeout=_UI_MS)
    expect(_space_frame(page).get_by_label("Draft")).to_have_value("")
