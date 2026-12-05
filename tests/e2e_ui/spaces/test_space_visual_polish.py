"""E2E: layout of spaces' quotes, chips, sheets and headings at the sizes they show.

Each test measures rendered boxes or computed styles, so each one fails on a layout that lets its
element overflow, crowd, or ignore the phone's bottom inset. No LLM runs: the records a space's
agent writes go through the same data tools.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import space_with_session
from tests.e2e_ui.spaces.test_space_data_story_column import _create_data_story, _story_frame
from tests.e2e_ui.spaces.test_space_hill_climber_evaluation import (
    _create_hill_climber,
    _rpc,
    _space_frame,
)

_UI_MS = 20_000
_PHONE = {"width": 390, "height": 844}
# An iPhone's home indicator inset, which the browser reports through the safe-area override.
_HOME_INDICATOR_INSET_PX = 34
_LONG_SOURCE = "warehouse.weekly_active_accounts_by_region_and_plan_tier_snapshot"
# Between two cards: a text line (20.8 px) with the composer's 6 px gap above and below it.
_MAX_QUOTE_GAP_PX = 34.0


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _box(locator) -> dict:
    return locator.evaluate(
        """(element) => {
          const box = element.getBoundingClientRect();
          return {top: box.top, bottom: box.bottom, left: box.left, right: box.right,
                  height: box.height};
        }"""
    )


def test_data_story_source_chips_stay_inside_their_card(page: Page, spaces_server: str) -> None:
    base = spaces_server
    space_id = _create_data_story(page, base)
    _rpc(
        base,
        space_id,
        "data.v1.create",
        {
            "collection": "ideas",
            "id": "current",
            "value": {
                "scanned_at": _now(),
                "window_days": 7,
                "sessions_read": 2,
                "ideas": [
                    {
                        "id": "long-source",
                        "title": "Weekly active accounts by region",
                        "question": "Did weekly active accounts change by region?",
                        "why": "A session compared regions.",
                        "effort": "quick",
                        "sources": [{"name": _LONG_SOURCE, "kind": "table"}],
                    }
                ],
            },
            "operation_id": uuid.uuid4().hex,
        },
    )
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{base}/space/{space_id}")
    story = _story_frame(page)
    chip = story.locator(".idea .chip", has_text="warehouse.weekly_active")
    expect(chip).to_be_visible(timeout=_UI_MS)

    card_box = _box(story.locator("article.idea").first)
    chip_box = _box(chip)
    # The chip is cut short inside the card rather than running past its right edge.
    assert chip_box["right"] <= card_box["right"] + 0.5, (chip_box, card_box)
    assert chip_box["left"] >= card_box["left"] - 0.5, (chip_box, card_box)


@pytest.mark.browser_context_args(viewport=_PHONE, is_mobile=True, has_touch=True)
def test_hill_climber_header_stays_on_one_line_on_a_phone(page: Page, spaces_server: str) -> None:
    base = spaces_server
    space_id = _create_hill_climber(page, base)
    _seed_planned_climb(base, space_id)
    page.set_viewport_size(_PHONE)
    page.goto(f"{base}/space/{space_id}")
    frame = _space_frame(page)
    pill = frame.locator(".needs-pill")
    expect(pill).to_be_visible(timeout=60_000)

    heading = _box(frame.locator(".topbar h1"))
    # One line of the heading's 18 px type, and a pill that doesn't wrap onto three lines.
    assert heading["height"] < 30, heading
    assert _box(pill)["height"] < 30, _box(pill)


def test_hill_climber_plan_headings_share_one_style(page: Page, spaces_server: str) -> None:
    base = spaces_server
    space_id = _create_hill_climber(page, base)
    _seed_planned_climb(base, space_id)
    page.goto(f"{base}/space/{space_id}")
    frame = _space_frame(page)
    expect(frame.get_by_role("button", name="Go: start climbing")).to_be_visible(timeout=60_000)

    headings = frame.locator("h4").evaluate_all(
        """(elements) => elements
          .filter((element) => element.closest('.card') &&
            [...element.closest('.card').querySelectorAll('h3')]
              .some((heading) => heading.textContent.startsWith('Plan')))
          .map((element) => {
            const style = getComputedStyle(element);
            return {text: element.textContent.trim(), transform: style.textTransform,
                    size: style.fontSize, spacing: style.letterSpacing};
          })"""
    )
    texts = [heading["text"] for heading in headings]
    assert {"Approach", "Each iteration", "Risks", "Your call"} <= set(texts), texts
    looks = {(heading["transform"], heading["size"], heading["spacing"]) for heading in headings}
    assert len(looks) == 1, headings


def test_reply_sheet_clears_the_home_indicator_on_a_phone(page: Page, spaces_server: str) -> None:
    space_id, _session_id = space_with_session(spaces_server, "Safe area probe")
    page.set_viewport_size(_PHONE)
    # The browser reports a home-indicator inset, as an iPhone does through `viewport-fit=cover`.
    cdp = page.context.new_cdp_session(page)
    cdp.send(
        "Emulation.setSafeAreaInsetsOverride",
        {
            "insets": {
                "top": 0,
                "left": 0,
                "right": 0,
                "bottom": _HOME_INDICATOR_INSET_PX,
            }
        },
    )
    page.goto(f"{spaces_server}/space/{space_id}")
    sheet_padding = _open_reply_sheet(page)
    assert sheet_padding >= _HOME_INDICATOR_INSET_PX, sheet_padding


def test_reply_quote_cards_sit_close_together(page: Page, spaces_server: str) -> None:
    space_id, _session_id = space_with_session(spaces_server, "Quote gap probe")
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{spaces_server}/space/{space_id}")
    _reply_to_selection(page)
    # Leave full screen, keeping the draft; a second selection adds a second quote card.
    page.get_by_role("button", name="Exit full screen, keeping the draft").click()
    _reply_to_selection(page)

    cards = page.get_by_test_id("composer-reply-quote").locator("blockquote")
    expect(cards).to_have_count(2, timeout=_UI_MS)
    first, second = _box(cards.nth(0)), _box(cards.nth(1))
    gap = second["top"] - first["bottom"]
    assert gap <= _MAX_QUOTE_GAP_PX, {"gap": gap, "first": first, "second": second}


def _reply_to_selection(page: Page) -> None:
    """Selects the space's story sentence with the mouse, then presses Reply."""
    story = (
        page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")
    )
    story.wait_for(timeout=_UI_MS)
    story.click(click_count=3)
    page.get_by_role("button", name=re.compile(r"^Reply")).click()


def _open_reply_sheet(page: Page) -> float:
    """Presses Reply on the selection and returns the reply sheet's bottom padding."""
    _reply_to_selection(page)
    sheet = page.get_by_test_id("space-composer-popover")
    expect(sheet).to_be_visible(timeout=_UI_MS)
    return float(
        sheet.evaluate("(element) => parseFloat(getComputedStyle(element).paddingBottom)")
    )


def _seed_planned_climb(base: str, space_id: str) -> None:
    """A planned climb with a plan that has every section the plan card shows."""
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
                "stage": "planned",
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
                "plan": {
                    "revision": 1,
                    "summary": "Cache the job summaries and batch the run lookups.",
                    "markdown": (
                        "Measure five runs.\n\n### Approach\n\nChange one thing at a time."
                    ),
                    "loop": ["Measure the baseline", "Change one thing", "Measure again"],
                    "budget": "Five iterations, then stop.",
                    "risks": ["Cache results can go stale"],
                },
                "updated_at": _now(),
            },
            "operation_id": uuid.uuid4().hex,
        },
    )
