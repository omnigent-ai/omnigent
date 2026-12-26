"""E2E (hermetic): start a GitHub Copilot session with a picked model and effort.

The copilot-native harness is listed with the other native harnesses on the
new-chat landing screen. Its model list is the signed-in Copilot account's,
served by the host, and each model carries its own effort ladder. Picking a
model and an effort before the session starts must send both on the create
call, the fields the copilot-native launch turns into ``--model`` and
``--reasoning-effort``.

The driving surface is the real SPA in a browser; only the server edges the
landing screen consults (hosts, agents, model-options) are faked, like the
sibling Codex test in ``test_codex_effort_prelaunch.py``.
"""

from __future__ import annotations

import json
import re
from typing import Any

from playwright.async_api import Route, async_playwright, expect

from tests._helpers.polling import poll_until_async
from tests.e2e_ui.start_session.test_start_session import (
    _HOST_ID,
    _close_entry_models,
    _open_entry_models,
    _register_common_routes,
    _run_in_fresh_loop,
)

_COPILOT_AGENT_ID = "ag_copilot_e2e"

# Host catalog rows shaped like ``omnigent.inner.copilot_models`` output.
_COPILOT_HOST_ROWS = [
    {
        "id": "auto",
        "displayName": "Auto",
        "isDefault": True,
        "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
    },
    {
        "id": "claude-opus-5",
        "displayName": "Claude Opus 5",
        "defaultReasoningEffort": "high",
        "supportedReasoningEfforts": [
            {"reasoningEffort": "medium"},
            {"reasoningEffort": "high"},
            {"reasoningEffort": "max"},
        ],
    },
]


def _copilot_native_agents_body() -> str:
    """Stub body for ``GET /v1/agents``: the native GitHub Copilot agent, alone."""
    return json.dumps(
        {
            "data": [
                {
                    "id": _COPILOT_AGENT_ID,
                    "name": "copilot-native-ui",
                    "display_name": "GitHub Copilot",
                    "description": "GitHub's coding agent",
                    "harness": "copilot-native",
                    "skills": [],
                }
            ]
        }
    )


def test_new_copilot_session_launches_with_picked_model_and_effort(
    seeded_session: tuple[str, str],
) -> None:
    """Pick a Copilot model and one of its efforts, then start the session.

    :param seeded_session: ``(base_url, session_id)`` from the spawned server.
    """
    base_url, session_id = seeded_session
    _run_in_fresh_loop(_drive_copilot_prelaunch(base_url, session_id))


async def _drive_copilot_prelaunch(base_url: str, session_id: str) -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context()
        page = await context.new_page()
        try:
            create_bodies: list[dict[str, Any]] = []
            await _register_common_routes(
                page,
                created_session_id=session_id,
                create_bodies=create_bodies,
                agents_body=_copilot_native_agents_body(),
            )

            # Only the stubbed Copilot agent may feed the picker.
            async def handle_agent_scan(route: Route) -> None:
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"data": []}),
                )

            async def handle_model_options(route: Route) -> None:
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"models": _COPILOT_HOST_ROWS}),
                )

            await page.route(
                re.compile(r"/v1/sessions\?(?!.*pinned=).*visibility=mine"), handle_agent_scan
            )
            await page.route(
                f"**/v1/hosts/{_HOST_ID}/harnesses/copilot-native/model-options",
                handle_model_options,
            )
            await page.add_init_script(
                f"""window.localStorage.setItem(
                    "omnigent:recent-workspaces",
                    JSON.stringify({{ {_HOST_ID}: ["/work/repo"] }})
                );"""
            )

            await page.goto(f"{base_url}/")
            await page.get_by_test_id("new-chat-landing-input").wait_for(
                state="visible", timeout=30_000
            )
            await _open_entry_models(page, _COPILOT_AGENT_ID)

            models = page.get_by_test_id("new-chat-landing-agent-models")
            await expect(models).to_contain_text("Claude Opus 5")
            await page.get_by_test_id("new-chat-landing-agent-model-claude-opus-5").click()

            # Only the picked model's own rungs are offered.
            await expect(page.get_by_test_id("new-chat-landing-agent-effort-low")).to_have_count(0)
            effort = page.get_by_test_id("new-chat-landing-agent-effort-max")
            await expect(effort).to_be_visible()
            await effort.click()
            await expect(effort).to_have_attribute("aria-checked", "true")
            await _close_entry_models(page)

            await page.get_by_test_id("new-chat-landing-input").fill("set up the project")
            await page.get_by_test_id("new-chat-landing-submit").click()
            await poll_until_async(lambda: len(create_bodies) == 1)
            body = create_bodies[0]
            assert body["agent_id"] == _COPILOT_AGENT_ID, body
            assert body.get("model_override") == "claude-opus-5", body
            assert body.get("reasoning_effort") == "max", body
        finally:
            await context.close()
            await browser.close()
