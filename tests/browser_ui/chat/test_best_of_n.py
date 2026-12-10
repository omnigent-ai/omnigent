"""Best-of-N launch, grid comparison and keep, as the user sees them.

The requests behind them are pinned in ``web/src/lib/bestOfN.test.ts``, and the
server's side in ``tests/server/integration/test_session_orchestration.py``.
"""

from __future__ import annotations

import json
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, Route, expect

from tests._helpers.picker_routes import OWN_AGENTS
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    chat_session_handle,
    list_payload,
    message_item,
)
from tests.browser_ui.conftest import BrowserContract

_GROUP = "omnigent.best_of_n.group"
_AGENTS = [
    {
        "id": "ag_claude",
        "name": "claude-native-ui",
        "display_name": "Claude Code",
        "harness": "claude-native",
        "skills": [],
    },
    {
        "id": "ag_codex",
        "name": "codex-native-ui",
        "display_name": "Codex",
        "harness": "codex-native",
        "skills": [],
    },
]


def _screenshot(page: Page, artifacts: Path, name: str) -> None:
    page.screenshot(path=str(artifacts / f"{name}.png"))


def _apply_patches(handle: ChatSessionContract) -> None:
    """Merge label patches and archive like the server does."""
    api = re.compile(rf"^{re.escape(handle.base_url)}/v1/sessions/{handle.session_id}(?:\?.*)?$")

    def patch(route: Route) -> None:
        if route.request.method != "PATCH":
            route.fallback()
            return
        body = json.loads(route.request.post_data or "{}")
        snapshot = handle.session_snapshot()
        if "labels" in body:
            handle.update_session(labels={**snapshot["labels"], **body["labels"]})
        if "archived" in body:
            handle.update_session(archived=body["archived"])
        route.fulfill(json=handle.session_snapshot())

    handle.contract.route(api, patch)


def _apply_keeps(
    contract: BrowserContract, attempts: list[ChatSessionContract], keeps: list[dict[str, Any]]
) -> None:
    """Record the run's kept attempt and archive the others like the server does."""
    by_id = {attempt.session_id: attempt for attempt in attempts}
    api = re.compile(rf"^{re.escape(contract.base_url)}/v1/sessions/([^/]+)/best-of-n/keep$")

    def keep(route: Route) -> None:
        match = api.match(route.request.url)
        assert match is not None
        kept_id = match.group(1)
        body = json.loads(route.request.post_data or "{}")
        keeps.append({"kept": kept_id, **body})
        for session_id in [kept_id, *body["archive_session_ids"]]:
            attempt = by_id[session_id]
            labels = attempt.session_snapshot()["labels"]
            attempt.update_session(labels={**labels, "omnigent.best_of_n.kept": kept_id})
            if session_id != kept_id:
                attempt.update_session(archived=True)
        route.fulfill(
            json={
                "kept_session_id": kept_id,
                "archived_session_ids": body["archive_session_ids"],
                "updated_at": 1_700_000_000,
            }
        )

    contract.route(api, keep)


@pytest.mark.browser_context_args(device_scale_factor=2)
def test_best_of_n_starts_attempts_in_a_grid_and_keeps_one(
    page: Page, browser_contract: BrowserContract, output_path: str
) -> None:
    artifacts = Path(output_path)
    artifacts.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        source, *attempts = [
            stack.enter_context(
                contextmanager(chat_session_handle)(page, browser_contract, session_id=session_id)
            )
            for session_id in ("bon-source", "bon-1", "bon-2", "bon-3")
        ]
        source.update_session(
            title="Fix the flaky login test",
            workspace="/repo-worktrees/login",
            agent_id="ag_codex",
            family={"id": "bon-source", "representative_id": "bon-source", "pinned": False},
        )
        source.set_items(
            [
                message_item(
                    "q-1", "user", "Make the login test pass reliably", response_id="r-1"
                ),
                message_item("a-1", "assistant", "Working on it", response_id="r-1"),
            ]
        )
        created: list[dict[str, Any]] = []
        for attempt in attempts:
            attempt.set_items(
                [
                    message_item(
                        f"{attempt.session_id}-a",
                        "assistant",
                        "On it",
                        response_id=f"{attempt.session_id}-r",
                    )
                ]
            )
            _apply_patches(attempt)
        keeps: list[dict[str, Any]] = []
        _apply_keeps(browser_contract, attempts, keeps)

        def sessions(route: Route) -> None:
            if route.request.method == "POST":
                body = json.loads(route.request.post_data or "{}")
                attempt = attempts[len(created)]
                created.append(body)
                attempt.update_session(
                    title=body["title"],
                    agent_id=body["agent_id"],
                    labels={_GROUP: body["labels"][_GROUP]},
                    family={
                        "id": "bon-source",
                        "representative_id": "bon-source",
                        "pinned": False,
                    },
                )
                route.fulfill(status=201, json=attempt.session_snapshot())
                return
            rows = [source, *attempts[: len(created)]]
            route.fulfill(
                json=list_payload(
                    [
                        row.session_snapshot()
                        for row in rows
                        if not row.session_snapshot().get("archived")
                    ]
                )
            )

        browser_contract.route(
            re.compile(rf"^{re.escape(browser_contract.base_url)}/v1/sessions(?:\?.*)?$"), sessions
        )
        browser_contract.json("/v1/agents", {"data": _AGENTS})
        browser_contract.json(OWN_AGENTS, {"data": []})
        browser_contract.json(
            "/v1/info",
            {
                "single_user": True,
                "sibling_sessions": True,
                "features": {"best_of_n": True, "grid_sessions_display_ui": True},
            },
        )
        browser_contract.json(
            "/health",
            {
                "sessions": {
                    s.session_id: {"host_online": True, "runner_online": True}
                    for s in (source, *attempts)
                }
            },
        )

        page.set_viewport_size({"width": 1600, "height": 1000})
        page.goto(source.url)
        expect(page.get_by_text("Working on it", exact=True)).to_be_visible()

        row = page.locator('aside [data-sidebar-session-id="bon-source"]')
        row.click(button="right")
        page.get_by_role("menuitem", name="Best of N…").click()
        dialog = page.get_by_test_id("best-of-n-dialog")
        expect(dialog.get_by_test_id("best-of-n-prompt")).to_have_value(
            "Make the login test pass reliably"
        )
        expect(dialog.get_by_test_id("best-of-n-attempt-0")).to_have_text("Codex")
        expect(dialog.get_by_test_id("best-of-n-attempt-1")).to_have_text("Claude Code")
        dialog.get_by_test_id("best-of-n-add-attempt").click()
        expect(dialog.get_by_text("New worktrees of /repo", exact=True)).to_be_visible()
        _screenshot(page, artifacts, "1-best-of-n-dialog")
        dialog.get_by_test_id("best-of-n-start").click()

        expect(page).to_have_url(re.compile(r"/grid/[^/]+$"))
        expect(page.locator("[data-grid-session]")).to_have_count(3)
        for attempt in attempts:
            expect(page.locator(f'[data-grid-session="{attempt.session_id}"]')).to_be_visible()

            expect(
                page.locator(f'aside [data-sidebar-session-id="{attempt.session_id}"]')
            ).to_be_visible()
        _screenshot(page, artifacts, "2-best-of-n-grid")

        kept = page.locator('[data-grid-session="bon-2"]')
        kept.get_by_role("button", name="Keep Attempt 2 · Claude Code").click()
        keep_dialog = page.get_by_test_id("keep-attempt-dialog")
        expect(keep_dialog.get_by_test_id("keep-attempt-others")).to_have_text(
            "Attempt 1 · CodexAttempt 3 · Claude Code"
        )
        _screenshot(page, artifacts, "3-keep-attempt")
        keep_dialog.get_by_test_id("keep-attempt-confirm").click()

        expect(page).to_have_url(re.compile(r"/c/bon-2$"))
        assert keeps == [
            {
                "kept": "bon-2",
                "archive_session_ids": ["bon-1", "bon-3"],
                "delete_worktrees": False,
                "expected_kept_session_id": None,
            }
        ]
        expect(
            page.get_by_text("Kept Attempt 2 · Claude Code. Archived 2 other attempts.")
        ).to_be_visible()
        # The kept attempt stays in the sidebar; the others leave it.
        expect(page.locator('aside [data-sidebar-session-id="bon-2"]')).to_be_visible()
        for archived in ("bon-1", "bon-3"):
            expect(page.locator(f'aside [data-sidebar-session-id="{archived}"]')).to_have_count(0)
        _screenshot(page, artifacts, "4-kept-attempt")
