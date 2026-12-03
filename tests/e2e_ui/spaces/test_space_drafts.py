"""E2E: an unbuilt space is the viewer's draft, and leaving New session keeps it.

Build from New space creates the space before its build message is sent. Leaving the composer
in the app (the Spaces sidebar link) or reloading the page must keep that space: the space
list shows it as a draft, Discard asks first, and the notice after it offers Undo, which
brings the space back. Runs on a dedicated server with the spaces feature on; no LLM or host
runs, so the build is never sent.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_DESCRIPTION = "Watch our checkout error rate"
_UI_MS = 20_000


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run a server with ``OMNIGENT_FEATURES=spaces`` and yield its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("spaces_drafts_server"),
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


def _spaces(base: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/spaces", timeout=10.0)
    resp.raise_for_status()
    return resp.json()["items"]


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

    # Leaving New session in the app keeps the space: it is still there, as a draft.
    page.get_by_test_id("spaces-nav").click()
    expect(row).to_contain_text("Draft · not built yet", timeout=_UI_MS)
    assert [item["id"] for item in _spaces(base)] == [space["id"]]

    # So does a reload, which the list reads from the server.
    page.reload()
    expect(page.get_by_role("button", name=f"Resume building {name}")).to_be_visible(
        timeout=_UI_MS
    )

    # Discard asks first; its notice offers Undo, which brings the space back.
    page.get_by_role("button", name=f"Actions for {name}").click()
    page.get_by_role("menuitem", name="Discard draft").click()
    confirm = page.get_by_role("dialog", name="Discard draft?")
    confirm.get_by_role("button", name="Discard draft").click()
    expect(page.get_by_text(f"“{name}” deleted")).to_be_visible(timeout=_UI_MS)
    poll_until(lambda: not _spaces(base), timeout_s=30.0)

    page.get_by_role("button", name="Undo").click()
    expect(page.get_by_role("button", name=f"Resume building {name}")).to_be_visible(
        timeout=_UI_MS
    )
    [restored] = _spaces(base)
    assert restored["id"] == space["id"]
    assert restored["draft"] == {"description": _DESCRIPTION}
