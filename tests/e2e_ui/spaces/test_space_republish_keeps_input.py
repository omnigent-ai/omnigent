"""E2E: publishing a newer version of a space keeps what the viewer is typing.

A space frame the viewer has used keeps running the version on screen. The new version
waits behind a "New version available" notice until the viewer chooses Reload, which
clears the frame. The publish happens through the server while the frame watches a
collection, so the change reaches the page the way it does in a real session.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_DRAFT_TEXT = "half written thought"
_UI_MS = 20_000


def _page_html(version: str) -> str:
    return f"""<!doctype html><html><body>
<p id="version">{version}</p>
<input id="draft" aria-label="Draft">
<script>
window.omnigent.connect().then(function (client) {{
  client.data.collection("notes").watch(function () {{}}, {{ intervalMs: 1000 }});
}});
</script></body></html>"""


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run a server with ``OMNIGENT_FEATURES=spaces`` and yield its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("spaces_republish_server"),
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
    frame = page.frame_locator("iframe[sandbox]")
    draft = frame.get_by_label("Draft")
    expect(frame.locator("#version")).to_have_text("version one", timeout=_UI_MS)
    draft.fill(_DRAFT_TEXT)

    with httpx.Client(base_url=spaces_server, timeout=30.0, trust_env=False) as client:
        current = client.get(f"/v1/spaces/{space_id}").json()
        _publish(client, space_id, _page_html("version two"), if_version=current["version"])

    expect(page.get_by_text("New version available.")).to_be_visible(timeout=_UI_MS)
    # The page keeps the version on screen, and the draft is still there after the notice.
    page.wait_for_timeout(3_000)
    expect(draft).to_have_value(_DRAFT_TEXT)
    expect(frame.locator("#version")).to_have_text("version one")

    page.get_by_role("button", name="Reload").click()
    expect(frame.locator("#version")).to_have_text("version two", timeout=_UI_MS)
    expect(draft).to_have_value("")
