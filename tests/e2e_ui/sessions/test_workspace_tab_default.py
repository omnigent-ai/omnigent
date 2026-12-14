"""A session keeps the Agents tool selected when navigating to its main agent."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle


def test_agents_tab_survives_return_to_unvisited_root(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A main-agent click keeps Agents selected when the root has no saved tab."""
    base_url, root_id = seeded_session
    child_response = post_session_bundle(
        httpx.post,
        f"{base_url}/v1/sessions",
        _build_hello_world_bundle(),
        metadata={"parent_session_id": root_id},
        timeout=30.0,
    )
    child_response.raise_for_status()
    child_id = child_response.json()["session_id"]
    try:
        page.goto(f"{base_url}/c/{child_id}")
        rail = page.get_by_role("complementary", name="Workspace")
        expect(rail).to_be_visible(timeout=60_000)
        tools = page.get_by_role("toolbar", name="Session tools")
        agents_tool = tools.get_by_role("button", name="Agents", exact=True)
        agents_tool.click()
        expect(agents_tool).to_have_attribute("aria-pressed", "true")
        main_row = rail.get_by_test_id("subagent-main-row")
        expect(main_row).to_have_attribute("href", f"/c/{root_id}")

        main_row.click()

        expect(page).to_have_url(f"{base_url}/c/{root_id}")
        expect(agents_tool).to_have_attribute("aria-pressed", "true")
    finally:
        httpx.delete(f"{base_url}/v1/sessions/{child_id}", timeout=10.0).raise_for_status()
