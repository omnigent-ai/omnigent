"""E2E: a data story's text, charts and cards share one reading column.

At a wide viewport the chart boxes must start and end where the story's paragraphs do, and each
chart's drawing must fill its box. At a narrow viewport everything fills the page. No LLM runs: the
story and its series are written through the same records the space session writes.

"""

from __future__ import annotations

import uuid

import httpx
from playwright.sync_api import FrameLocator, Page

from tests._helpers.polling import poll_until
from tests.e2e_ui.spaces.test_space_hill_climber_evaluation import _rpc

_UI_MS = 20_000
_UI_S = 20.0
_WIDE = 1600
_NARROW = 400
_EDGE_TOLERANCE_PX = 1.0

_STORY = {
    "idea_id": "checkout-funnel",
    "title": "Checkout loses most people at payment",
    "question": "Which checkout step loses the most people this week?",
    "built_at": "2026-12-01T10:00:00+00:00",
    "headline": {
        "label": "Payment completion",
        "value": "66.1",
        "unit": "%",
        "delta": "-5.2 pts since Nov 3",
        "direction": "down",
        "good": "up",
        "context": "Week of Dec 1, against Nov 3",
    },
    "summary": (
        "Payment completion fell from 71.3% to 66.1% over five weeks while cart and confirm "
        "barely moved, so the loss is at the payment step."
    ),
    "sections": [
        {
            "id": "trend",
            "heading": "The drop is at payment",
            "body": "Cart stayed near 92%. Payment fell every week after the provider change.",
            "chart": "funnel-weekly",
            "takeaway": "Most of the lost checkouts are at payment.",
        },
    ],
    "sources": [{"name": "analytics.funnel_daily", "kind": "table", "as_of": "2026-12-01"}],
    "caveats": "Partial weeks are excluded.",
}

_FUNNEL = {
    "title": "Completion by step",
    "kind": "line",
    "x_label": "Week",
    "y_label": "Share",
    "unit": "%",
    "series": [
        {
            "name": "Cart",
            "points": [
                {"x": week, "y": y}
                for week, y in zip(
                    ["Nov 3", "Nov 10", "Nov 17", "Nov 24", "Dec 1"],
                    [92.1, 91.8, 92.4, 91.9, 92.0],
                    strict=True,
                )
            ],
        },
        {
            "name": "Payment",
            "points": [
                {"x": week, "y": y}
                for week, y in zip(
                    ["Nov 3", "Nov 10", "Nov 17", "Nov 24", "Dec 1"],
                    [71.3, 70.8, 68.9, 67.2, 66.1],
                    strict=True,
                )
            ],
        },
    ],
    "annotations": [{"x": "Nov 17", "series": "Payment", "label": "Provider change"}],
}

# An element's box; for a chart box also its SVG and the box's horizontal padding and border.
_GEOMETRY_JS = """(element) => {
  const box = element.getBoundingClientRect();
  const style = getComputedStyle(element);
  const chrome = ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth']
    .reduce((sum, name) => sum + parseFloat(style[name]), 0);
  const svg = element.querySelector('svg.chart');
  return {
    left: box.left,
    right: box.right,
    width: box.width,
    chrome,
    svgWidth: svg ? svg.getBoundingClientRect().width : null,
    viewBoxWidth: svg ? svg.viewBox.baseVal.width : null,
  };
}"""


def _create_data_story(page: Page, base: str) -> str:
    """Make the space from its template, as a viewer would, and return its ID."""
    before = {s["id"] for s in httpx.get(f"{base}/v1/spaces", timeout=10.0).json()["items"]}
    page.goto(f"{base}/space")
    page.get_by_test_id("new-space-button").click()
    page.get_by_role("button", name="Data story").click()
    page.get_by_role("button", name="Use template").click()

    def space_id() -> str | None:
        items = httpx.get(f"{base}/v1/spaces", timeout=10.0).json()["items"]
        return next(
            (s["id"] for s in items if s.get("name") == "Data story" and s["id"] not in before),
            None,
        )

    poll_until(lambda: space_id() is not None, timeout_s=40.0)
    created = str(space_id())
    poll_until(
        lambda: httpx.get(f"{base}/v1/spaces/{created}/content", timeout=10.0).status_code == 200,
        timeout_s=40.0,
    )
    return created


def _write_story(base: str, space_id: str) -> None:
    """Write the story and its chart the way the space session's data tools do."""
    for collection, record_id, value in (
        ("series", "funnel-weekly", _FUNNEL),
        ("story", "current", _STORY),
    ):
        _rpc(
            base,
            space_id,
            "data.v1.create",
            {
                "collection": collection,
                "id": record_id,
                "value": value,
                "operation_id": uuid.uuid4().hex,
            },
        )


def _story_frame(page: Page) -> FrameLocator:
    """The story document, two sandboxed frames deep inside the space page."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")


def _geometry(locator) -> dict:
    return locator.evaluate(_GEOMETRY_JS)


def _column_lines_up(story: FrameLocator) -> bool:
    """Whether the chart box's edges match the section text's and the summary's."""
    chart_box = _geometry(story.locator("#section-trend .chart-box"))
    paragraphs = (
        _geometry(story.locator("#section-trend .body")),
        _geometry(story.locator(".summary-text")),
    )
    return all(
        abs(chart_box["left"] - paragraph["left"]) <= _EDGE_TOLERANCE_PX
        and abs(chart_box["right"] - paragraph["right"]) <= _EDGE_TOLERANCE_PX
        for paragraph in paragraphs
    )


def _drawn_to_box(story: FrameLocator) -> bool:
    """Whether the chart's drawing coordinates span exactly its box's content width."""
    chart_box = _geometry(story.locator("#section-trend .chart-box"))
    content_width = chart_box["width"] - chart_box["chrome"]
    return abs(chart_box["viewBoxWidth"] - content_width) <= _EDGE_TOLERANCE_PX


def _fills_page(story: FrameLocator) -> bool:
    """Whether the chart box and the section text are as wide as the page's story area."""
    view = _geometry(story.locator("#view"))
    chart_box = _geometry(story.locator("#section-trend .chart-box"))
    body = _geometry(story.locator("#section-trend .body"))
    return (
        abs(chart_box["width"] - view["width"]) <= _EDGE_TOLERANCE_PX
        and abs(body["width"] - view["width"]) <= _EDGE_TOLERANCE_PX
    )


def test_data_story_chart_and_text_share_one_column(page: Page, spaces_server: str) -> None:
    base = spaces_server
    space_id = _create_data_story(page, base)
    _write_story(base, space_id)

    page.set_viewport_size({"width": _WIDE, "height": 900})
    page.goto(f"{base}/space/{space_id}")
    story = _story_frame(page)
    story.locator(".chart-box").first.wait_for(timeout=_UI_MS)
    # Renders settle asynchronously, so wait for the layout to match before measuring.
    poll_until(lambda: _column_lines_up(story), timeout_s=_UI_S)

    chart_box = _geometry(story.locator("#section-trend .chart-box"))
    # The chart box lines up with the paragraphs' left and right edges.
    assert _column_lines_up(story)
    # The chart's drawing coordinates span its box, so its labels keep their size.
    assert _drawn_to_box(story)
    assert abs(chart_box["svgWidth"] - (chart_box["width"] - chart_box["chrome"])) <= (
        _EDGE_TOLERANCE_PX
    )
    # The column is narrower than the page, so the text does not fill the width.
    view = _geometry(story.locator("#view"))
    assert chart_box["width"] < view["width"] - 100

    page.set_viewport_size({"width": _NARROW, "height": 800})
    poll_until(lambda: _fills_page(story) and _drawn_to_box(story), timeout_s=_UI_S)

    # In a narrow page the chart box and the text both fill the page's width, and the chart is
    # still drawn to its box.
    assert _fills_page(story)
    assert _drawn_to_box(story)
