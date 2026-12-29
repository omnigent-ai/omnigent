"""E2E: a Hill climber whose evaluation stopped shows the failure and offers Evaluate again.

An evaluation can end without a verdict: the session that ran it stops, its action ends
``failed``, and the climb stays ``evaluating``. The page must show that failure, offer Evaluate
again instead of an endless "evaluating" spinner, and keep Pick a different target out of reach
while the evaluation runs. The failure must still show after a reload, because the page reads the
space's action ledger, not only the requests it sent in this page. No LLM runs: the agent's writes
go through the same records and action endpoints its tools use.

Set ``SPACE_TEMPLATE_SHOTS`` to a directory to save the stage screenshots.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
from playwright.sync_api import FrameLocator, Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

_UI_MS = 20_000
_FAILURE = "The session stopped before it finished checking the metric."
_WORKING = "Checking the metric and where it can be measured"
_SHOTS = os.environ.get("SPACE_TEMPLATE_SHOTS")


def _rpc(base: str, space_id: str, method: str, params: dict) -> dict:
    """Call one data method as the space's agent does: against the current revision."""
    revision = httpx.get(f"{base}/v1/spaces/{space_id}/content", timeout=10.0).json()[
        "revision_id"
    ]
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": uuid.uuid4().hex,
            "revision_id": revision,
            "method": method,
            "params": params,
        },
        timeout=15.0,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def _create_hill_climber(page: Page, base: str) -> str:
    """Make the space from its template, as a viewer would, and return its ID."""
    before = {s["id"] for s in httpx.get(f"{base}/v1/spaces", timeout=10.0).json()["items"]}
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    page.get_by_role("button", name="Hill climber").click()
    page.get_by_role("button", name="Use template").click()

    def space_id() -> str | None:
        items = httpx.get(f"{base}/v1/spaces", timeout=10.0).json()["items"]
        return next(
            (s["id"] for s in items if s.get("name") == "Hill climber" and s["id"] not in before),
            None,
        )

    poll_until(lambda: space_id() is not None, timeout_s=30.0)
    created = str(space_id())
    poll_until(
        lambda: httpx.get(f"{base}/v1/spaces/{created}/content", timeout=10.0).status_code == 200,
        timeout_s=30.0,
    )
    # The page sends a space without a session back to New session, so bind one.
    bound = httpx.put(
        f"{base}/v1/spaces/{created}/session", json={"session_id": _session(base)}, timeout=10.0
    )
    bound.raise_for_status()
    return created


def _session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def _seed_suggestion(base: str, space_id: str) -> None:
    _rpc(
        base,
        space_id,
        "data.v1.create",
        {
            "collection": "suggestions",
            "id": "s-latency",
            "value": {
                "title": "p95 latency of the ListJobs API",
                "description": "Slow responses for large accounts.",
                "evidence": [],
                "status": "open",
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
            "operation_id": uuid.uuid4().hex,
        },
    )


def _climb(base: str, space_id: str) -> dict:
    items = _rpc(base, space_id, "data.v1.list", {"collection": "climbs", "limit": 100})["items"]
    assert len(items) == 1, items
    return items[0]


def _set_stage(base: str, space_id: str, stage: str) -> None:
    """Write the stage the agent would write, keeping the rest of the record."""
    climb = _climb(base, space_id)
    _rpc(
        base,
        space_id,
        "data.v1.replace",
        {
            "collection": "climbs",
            "id": climb["id"],
            "value": {**climb["value"], "stage": stage},
            "if_version": climb["version"],
            "operation_id": uuid.uuid4().hex,
        },
    )


def _evaluations(base: str, space_id: str) -> list[dict]:
    """The space's evaluate_climb requests, oldest first, as the ledger lists them."""
    resp = httpx.get(f"{base}/v1/spaces/{space_id}/actions", timeout=10.0)
    resp.raise_for_status()
    return [item for item in resp.json()["items"] if item["value"]["action"] == "evaluate_climb"]


def _end_failed(base: str, space_id: str, request: dict, summary: str) -> None:
    """Report the request ended failed, as the agent's action tool does."""
    resp = httpx.patch(
        f"{base}/v1/spaces/{space_id}/actions/{request['id']}",
        json={
            "if_version": request["version"],
            "operation_id": uuid.uuid4().hex,
            "state": "failed",
            "summary": summary,
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.text


def _space_frame(page: Page) -> FrameLocator:
    """The template's document: the host wraps the space in its own sandboxed frame."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe#space")


def _shot(page: Page, name: str) -> None:
    if _SHOTS:
        Path(_SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(_SHOTS) / f"{name}.png"))


def test_stopped_evaluation_shows_failure_and_offers_evaluate_again(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id = _create_hill_climber(page, base)
    _seed_suggestion(base, space_id)
    page.goto(f"{base}/space/{space_id}")
    frame = _space_frame(page)

    # Suggestions load on the page's own poll, so allow for a first poll after the page opens.
    climb_this = frame.get_by_role("button", name="Climb this", exact=True).first
    expect(climb_this).to_be_visible(timeout=60_000)
    # Climb this creates the climb (stage new) and requests its evaluation.
    climb_this.click()
    poll_until(lambda: len(_evaluations(base, space_id)) == 1, timeout_s=30.0)
    climb_id = _climb(base, space_id)["id"]

    # The agent starts checking. While the request is open, a discard is not offered.
    _set_stage(base, space_id, "evaluating")
    expect(frame.get_by_text(_WORKING)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Pick a different target")).to_have_count(0)

    # The session stops: its request ends failed, and the climb is left evaluating.
    _end_failed(base, space_id, _evaluations(base, space_id)[-1], _FAILURE)
    expect(frame.get_by_text("Ended: failed")).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_text(_FAILURE)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Evaluate again")).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_text("The agent is evaluating this target…")).to_have_count(0)
    expect(frame.get_by_role("button", name="Pick a different target")).to_have_count(0)
    _shot(page, "hill-climber-stopped-evaluation")

    # After a reload the failure and the retry offer remain; no spinner replaces them.
    page.reload()
    frame = _space_frame(page)
    expect(frame.get_by_text(_FAILURE)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Evaluate again")).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_text("The agent is evaluating this target…")).to_have_count(0)
    expect(frame.get_by_role("button", name="Pick a different target")).to_have_count(0)
    _shot(page, "hill-climber-stopped-evaluation-after-reload")

    # Evaluate again requests a new evaluation of the same climb.
    frame.get_by_role("button", name="Evaluate again").click()
    poll_until(lambda: len(_evaluations(base, space_id)) == 2, timeout_s=30.0)
    assert _evaluations(base, space_id)[-1]["value"]["params"]["climb_id"] == climb_id
