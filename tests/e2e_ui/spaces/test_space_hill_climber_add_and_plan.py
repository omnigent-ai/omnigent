"""E2E: a Hill climber's idea field works by click, and the plan step shows its ideas before Go.

The plan step lists the agent's proposed hypotheses beside the plan and has the same idea field as
the climbing view, so the person can add an idea before saying go. An idea added there is saved as
the person's own and stays through a reload. The Add button in the climbing view saves an idea when
clicked. No LLM runs: the agent's writes go through the same records its tools use.

Set ``SPACE_TEMPLATE_SHOTS`` to a directory to save the plan step screenshots.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.spaces.test_space_hill_climber_evaluation import (
    _create_hill_climber,
    _rpc,
    _set_stage,
    _shot,
    _space_frame,
)

_UI_MS = 20_000
# An idle page sees an outside write on its change check, every 30 s (with jitter).
_IDLE_UI_MS = 45_000
_IDEA_PLACEHOLDER = "Your idea to try next"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _seed_climb(base: str, space_id: str, stage: str, plan: dict | None = None) -> None:
    """Write the one climb the page shows, at the stage the agent would have left it."""
    _rpc(
        base,
        space_id,
        "data.v1.create",
        {
            "collection": "climbs",
            "id": "c1",
            "value": {
                "title": "p95 latency of the ListJobs API",
                "source": "suggested",
                "stage": stage,
                "metric": {
                    "name": "p95 latency",
                    "unit": "ms",
                    "direction": "lower",
                    "baseline": 640,
                    "target": 500,
                },
                "feasibility": {
                    "verdict": "feasible",
                    "clear_metric": "yes",
                    "environment": "local",
                },
                "plan": plan
                if plan is not None
                else {
                    "revision": 1,
                    "summary": "Cache the job summaries and batch the run lookups.",
                    "markdown": "Measure five runs, changing one thing at a time.",
                },
                "updated_at": _now(),
            },
            "operation_id": uuid.uuid4().hex,
        },
    )


def _seed_proposed_idea(
    base: str, space_id: str, hypothesis_id: str, title: str, order: int
) -> None:
    """Write an idea the agent proposed while evaluating the target."""
    _rpc(
        base,
        space_id,
        "data.v1.create",
        {
            "collection": "hypotheses",
            "id": hypothesis_id,
            "value": {
                "climb_id": "c1",
                "title": title,
                "status": "proposed",
                "source": "agent",
                "order": order,
                "updated_at": _now(),
            },
            "operation_id": uuid.uuid4().hex,
        },
    )


def _hypotheses(base: str, space_id: str) -> list[dict]:
    return _rpc(base, space_id, "data.v1.list", {"collection": "hypotheses", "limit": 100})[
        "items"
    ]


def _saved_user_idea(base: str, space_id: str, title: str) -> dict | None:
    """The person's own idea with this title, as the space's records hold it."""
    return next(
        (
            item["value"]
            for item in _hypotheses(base, space_id)
            if item["value"]["title"] == title and item["value"]["source"] == "user"
        ),
        None,
    )


def test_ideas_are_added_by_click_in_the_plan_step_and_the_climbing_view(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id = _create_hill_climber(page, base)
    _seed_climb(base, space_id, "planned")
    _seed_proposed_idea(base, space_id, "h-batch", "Batch the run lookups", order=1)
    _seed_proposed_idea(base, space_id, "h-index", "Index runs by job and start time", order=2)

    page.goto(f"{base}/space/{space_id}")
    frame = _space_frame(page)
    expect(frame.get_by_text("Batch the run lookups", exact=True)).to_be_visible(timeout=60_000)
    expect(frame.get_by_text("Index runs by job and start time", exact=True)).to_be_visible(
        timeout=_UI_MS
    )
    expect(frame.get_by_role("button", name="Go: start climbing")).to_be_visible(timeout=_UI_MS)
    _shot(page, "hill-climber-plan-ideas")

    frame.get_by_placeholder(_IDEA_PLACEHOLDER).fill("Stream the JSON instead")
    frame.get_by_role("button", name="Add", exact=True).click()
    poll_until(
        lambda: _saved_user_idea(base, space_id, "Stream the JSON instead") is not None,
        timeout_s=15.0,
    )
    expect(frame.get_by_text("Stream the JSON instead", exact=True)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_placeholder(_IDEA_PLACEHOLDER)).to_have_value("")
    saved = _saved_user_idea(base, space_id, "Stream the JSON instead")
    assert saved is not None
    assert saved["climb_id"] == "c1"
    assert saved["status"] == "proposed"
    _shot(page, "hill-climber-plan-ideas-added")

    # After a reload the idea is still in the plan step, and Go is still there.
    page.reload()
    frame = _space_frame(page)
    expect(frame.get_by_text("Stream the JSON instead", exact=True)).to_be_visible(timeout=60_000)
    expect(frame.get_by_text("Batch the run lookups", exact=True)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_role("button", name="Go: start climbing")).to_be_visible(timeout=_UI_MS)

    # Once the person says go, the climbing view has the same idea field, and Add saves by click.
    _set_stage(base, space_id, "climbing")
    expect(frame.get_by_role("button", name="Go: start climbing")).to_have_count(
        0, timeout=_IDLE_UI_MS
    )
    frame.get_by_placeholder(_IDEA_PLACEHOLDER).fill("Cache the ACL checks")
    frame.get_by_role("button", name="Add", exact=True).click()
    poll_until(
        lambda: _saved_user_idea(base, space_id, "Cache the ACL checks") is not None,
        timeout_s=15.0,
    )
    expect(frame.get_by_text("Cache the ACL checks", exact=True)).to_be_visible(timeout=_UI_MS)
    expect(frame.get_by_placeholder(_IDEA_PLACEHOLDER)).to_have_value("")
