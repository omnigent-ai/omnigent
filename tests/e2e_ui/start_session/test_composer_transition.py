from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from tests.e2e_ui.start_session.test_start_session import (
    _HOST_ID,
    _close_entry_models,
    _open_entry_models,
    _register_common_routes,
    _run_in_fresh_loop,
)


@pytest.mark.parametrize("report_available", [True, False])
def test_selected_model_survives_delayed_create(
    seeded_session_pair: tuple[str, str, str], tmp_path: Path, report_available: bool
) -> None:
    _run_in_fresh_loop(_drive(*seeded_session_pair, tmp_path, report_available))


async def _drive(
    base_url: str, session_id: str, previous_id: str, output: Path, report_available: bool
) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1920, "height": 1000})
        release = asyncio.Event()
        snapshot_ready = asyncio.Event()
        selected = "claude-opus-4-8[1m]"
        selected_label = "Opus 4.8 (1M context)"
        previous = "claude-sonnet-5"
        rows = [{"id": selected, "model": selected, "displayName": selected_label}]
        create_bodies = []
        try:
            await _register_common_routes(
                page, created_session_id=session_id, create_bodies=create_bodies
            )
            await page.route(
                re.compile(r"/v1/sessions\?(?!.*pinned=).*visibility=mine"),
                lambda route: route.fulfill(json={"data": []}),
            )
            await page.route(
                f"**/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options",
                lambda route: route.fulfill(json={"models": rows}),
            )

            async def snapshot(route):
                if session_id in route.request.url:
                    await snapshot_ready.wait()
                response = await route.fetch()
                body = await response.json()
                body.update(
                    llm_model=(
                        previous
                        if previous_id in route.request.url
                        else selected
                        if report_available
                        else None
                    ),
                    model_options=rows,
                    harness="claude",
                    reasoning_effort="high",
                )
                body["labels"] = {
                    **body.get("labels", {}),
                    "omnigent.wrapper": "claude-code-native-ui",
                }
                await route.fulfill(response=response, json=body)

            for identity in (session_id, previous_id):
                await page.route(re.compile(rf"/v1/sessions/{identity}(?:\?.*)?$"), snapshot)

            async def create(route):
                if route.request.method != "POST":
                    await route.fallback()
                    return
                create_bodies.append(route.request.post_data_json)
                await release.wait()
                await route.fulfill(json={"id": session_id})

            await page.route(re.compile(r"/v1/sessions(?:\?.*)?$"), create)
            await page.goto(f"{base_url}/c/{previous_id}")
            await expect(page.get_by_test_id("composer-agent-config-value")).to_contain_text(
                previous
            )
            await page.evaluate(
                "localStorage.setItem('omnigent:recent-workspaces', "
                f"JSON.stringify({{{_HOST_ID}: ['/work/repo']}}))"
            )
            await page.get_by_test_id("new-chat-button").click()
            await _open_entry_models(page, "ag_claude_e2e")
            await page.get_by_role("menuitemcheckbox", name=selected_label, exact=True).click()
            await page.get_by_role("menuitemcheckbox", name="High", exact=True).click()
            await _close_entry_models(page)
            await page.evaluate("""() => {
              window.composerSamples = [];
              window.sawConversationLoading = false;
              const capture = () => {
                if (document.body.textContent.includes('Loading conversation…')) {
                  window.sawConversationLoading = true;
                }
                const selector = '[data-testid="composer-agent-config-value"]';
                const label = document.querySelector(selector);
                if (label) window.composerSamples.push({
                  path: location.pathname, text: label.textContent,
                  loading: Boolean(document.querySelector(
                    '[data-testid="composer-model-loading"]'))});
              };
              new MutationObserver(capture).observe(document.body,
                {subtree:true, childList:true, characterData:true});
            }""")
            await page.get_by_test_id("new-chat-landing-input").fill("Check model transition")
            await page.get_by_test_id("new-chat-landing-submit").click()
            await page.wait_for_url(re.compile(r"/c/temp"))
            label = page.get_by_test_id("composer-agent-config-value")
            await expect(label).to_be_visible()
            loading = page.get_by_test_id("composer-model-loading")
            await expect(loading).to_be_visible()
            await expect(label).not_to_contain_text(selected)
            await expect(label).to_contain_text("High")
            await page.locator("[data-composer-card]").screenshot(
                path=output / "temporary-model.png", animations="disabled"
            )
            release.set()
            await page.wait_for_url(f"{base_url}/c/{session_id}")
            assert len(create_bodies) == 1, create_bodies
            assert create_bodies[0]["model_override"] == selected, create_bodies
            assert create_bodies[0]["reasoning_effort"] == "high", create_bodies
            await page.locator("[data-composer-card]").screenshot(
                path=output / "bound-pending-model.png", animations="disabled"
            )
            await expect(loading).to_be_visible()
            await expect(label).not_to_contain_text(selected)
            await expect(label).to_contain_text("High")
            snapshot_ready.set()
            compact_selected_label = selected_label.replace(" (1M context)", " 1M")
            await expect(label).to_contain_text(compact_selected_label)
            await expect(loading).to_have_count(0)
            await page.locator("[data-composer-card]").screenshot(
                path=output / "bound-model.png", animations="disabled"
            )
            samples = await page.evaluate("window.composerSamples")
            assert not await page.evaluate("window.sawConversationLoading")
            assert any("/c/temp" in sample["path"] and sample["loading"] for sample in samples), (
                samples
            )
            assert all(
                previous not in sample["text"] and selected not in sample["text"]
                for sample in samples
            ), samples
            assert all(
                sample["loading"] or compact_selected_label in sample["text"] for sample in samples
            ), samples
        finally:
            release.set()
            snapshot_ready.set()
            await page.unroute_all(behavior="wait")
            await browser.close()


@pytest.mark.parametrize("failure_mode", ["response", "network"])
def test_failed_delayed_create_returns_temporary_draft(
    seeded_session_pair: tuple[str, str, str], failure_mode: str
) -> None:
    _run_in_fresh_loop(_drive_failed_create(*seeded_session_pair, failure_mode))


async def _drive_failed_create(
    base_url: str, session_id: str, previous_id: str, failure_mode: str
) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1920, "height": 1000})
        release = asyncio.Event()
        create_bodies = []
        try:
            await _register_common_routes(
                page, created_session_id=session_id, create_bodies=create_bodies
            )
            await page.route(
                re.compile(r"/v1/sessions\?(?!.*pinned=).*visibility=mine"),
                lambda route: route.fulfill(json={"data": []}),
            )

            async def fail_create(route):
                if route.request.method != "POST":
                    await route.fallback()
                    return
                create_bodies.append(route.request.post_data_json)
                await release.wait()
                if failure_mode == "network":
                    await route.abort("failed")
                else:
                    await route.fulfill(status=422, json={"detail": "Create rejected"})

            await page.route(re.compile(r"/v1/sessions(?:\?.*)?$"), fail_create)
            await page.goto(f"{base_url}/c/{previous_id}")
            await page.evaluate(
                "localStorage.setItem('omnigent:recent-workspaces', "
                f"JSON.stringify({{{_HOST_ID}: ['/work/repo']}}))"
            )
            await page.get_by_test_id("new-chat-button").click()
            await page.get_by_test_id("new-chat-landing-input").fill("Initial request")
            await page.get_by_test_id("new-chat-landing-submit").click()
            await page.wait_for_url(re.compile(r"/c/temp"))

            composer = page.get_by_label("Message the agent")
            await expect(composer).to_be_editable()
            await composer.fill("Follow-up typed during creation")
            temporary_path = page.url

            release.set()
            # A dropped create first looks for its session for up to 30 seconds.
            await page.wait_for_url(base_url + "/", timeout=45_000)
            await expect(page.get_by_test_id("new-chat-landing-input")).to_have_value(
                "Initial request\n\nFollow-up typed during creation"
            )
            assert len(create_bodies) == 1, create_bodies

            stored_drafts = await page.evaluate(
                "JSON.parse(sessionStorage.getItem('omnigent.sessionDrafts') || '{}')"
            )
            temporary_id = temporary_path.rsplit("/", 1)[-1]
            assert temporary_id not in stored_drafts, stored_drafts
        finally:
            release.set()
            await page.unroute_all(behavior="wait")
            await browser.close()
