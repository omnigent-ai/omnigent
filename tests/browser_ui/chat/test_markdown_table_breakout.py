"""Real-browser coverage for wide Markdown tables outgrowing the chat column.

The chat column caps every message block, so a many-column table only used the
column's width even when the transcript pane had space beside it. The table
wrapper now sizes to its table's content: tables narrower than the column keep
the column's width, wider tables grow toward the pane's right edge up to a
cap, and a table beyond the cap still scrolls inside its wrapper. This journey
pins the breakout at a wide viewport, its absence on a starved phone viewport,
and the no-page-horizontal-overflow guarantee at both.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.chat._geometry_helpers import PHONE, WIDE, box, open_live
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    message_item,
    tool_call_items,
)

_WIDE_COLUMN_COUNT = 10
_EXTRA_WIDE_COLUMN_COUNT = 18
_WIDE_TABLE_INDEX = 0
_NARROW_TABLE_INDEX = 1
_EXTRA_WIDE_TABLE_INDEX = 2
_NESTED_TABLE_INDEX = 3


def _table_markdown(column_count: int, row_count: int) -> str:
    header = "| Stage | " + " | ".join(f"Metric {n}" for n in range(1, column_count)) + " |"
    rule = "|" + " --- |" * column_count
    rows = "\n".join(
        f"| Stage {row} | "
        + " | ".join(f"{row * 1000 + column}" for column in range(1, column_count))
        + " |"
        for row in range(1, row_count + 1)
    )
    return "\n".join([header, rule, rows])


def _indented(markdown: str, indent: str = " " * 6) -> str:
    """Indent every line, e.g. to nest a table three list levels deep."""

    return "\n".join(indent + line if line else line for line in markdown.split("\n"))


_MESSAGE_MARKDOWN = (
    "Here is the run summary in prose, long enough to wrap onto several lines so the "
    "reading column's width is visible next to the tables below it.\n\n"
    f"{_table_markdown(_WIDE_COLUMN_COUNT, 4)}\n\n"
    "A short two-column table follows:\n\n"
    "| Key | Value |\n| --- | --- |\n| Region | us-west-2 |\n| Status | healthy |\n\n"
    "And a very wide table that cannot fit even the widened column:\n\n"
    f"{_table_markdown(_EXTRA_WIDE_COLUMN_COUNT, 3)}\n\n"
    "Tables nested in lists start further right, so their breakout budget must leave "
    "their indentation out:\n\n"
    "- Top level\n"
    "  - Middle level\n"
    "    - Leaf level\n"
    "\n"
    f"{_indented(_table_markdown(_WIDE_COLUMN_COUNT, 2))}\n\n"
    "Closing prose after the tables."
)

# Layout probe: table wrapper widths against the reading column, plus the
# transcript scroller's overflow state.
_GEOMETRY_PROBE = """() => {
    const markdown = document.querySelector('.chat-markdown');
    const wrappers = [...document.querySelectorAll(
        '.chat-markdown [data-streamdown="table-wrapper"]')];
    const scroller = document.querySelector('.transcript-hide-native-scrollbar');
    const pane = document.querySelector('.session-chat-transcript');
    return {
        markdownWidth: markdown.clientWidth,
        wrapperWidths: wrappers.map((wrapper) => wrapper.getBoundingClientRect().width),
        widestRightEdge: Math.max(...wrappers.map(
            (wrapper) => wrapper.getBoundingClientRect().right)),
        wrapperRightEdges: wrappers.map(
            (wrapper) => wrapper.getBoundingClientRect().right),
        paneRight: pane.getBoundingClientRect().right,
        scrollerOverflow: scroller.scrollWidth - scroller.clientWidth,
        innerOverflow: wrappers.map((wrapper) => {
            const inner = wrapper.querySelector('table').parentElement;
            return inner.scrollWidth - inner.clientWidth;
        }),
    };
}"""


@pytest.fixture
def table_chat(chat_session_contract: ChatSessionContract) -> ChatSessionContract:
    chat = chat_session_contract
    chat.set_items(
        [
            message_item(
                "table-breakout-assistant",
                "assistant",
                _MESSAGE_MARKDOWN,
                response_id="table-breakout-response",
            )
        ]
    )
    return chat


def test_tables_size_to_their_content_at_a_wide_viewport(
    page: Page, table_chat: ChatSessionContract
) -> None:
    """A wide viewport grows only the tables whose content needs the room."""
    open_live(page, table_chat, viewport=WIDE)
    expect(page.get_by_test_id("message-bubble")).to_be_visible()
    geometry = page.evaluate(_GEOMETRY_PROBE)

    assert len(geometry["wrapperWidths"]) == 4
    wide = geometry["wrapperWidths"][_WIDE_TABLE_INDEX]
    narrow = geometry["wrapperWidths"][_NARROW_TABLE_INDEX]
    extra_wide = geometry["wrapperWidths"][_EXTRA_WIDE_TABLE_INDEX]
    # A table narrower than the column keeps today's full column width.
    assert abs(narrow - geometry["markdownWidth"]) <= 2
    # A wider table grows past the column, only as far as its content needs.
    assert wide > geometry["markdownWidth"] + 100
    assert geometry["innerOverflow"][_WIDE_TABLE_INDEX] <= 1
    # A table beyond the breakout cap stops at the cap and scrolls inside.
    assert extra_wide > wide
    assert geometry["innerOverflow"][_EXTRA_WIDE_TABLE_INDEX] > 1
    # A table nested in lists starts further right, so its breakout must leave
    # its indentation out: every wrapper stays clear of the pane's right edge
    # (the inset the cap reserves), or the transcript would scroll sideways.
    assert geometry["widestRightEdge"] <= geometry["paneRight"] - 12
    assert geometry["scrollerOverflow"] <= 1


def test_starved_viewport_keeps_the_column_bound_table(
    page: Page, table_chat: ChatSessionContract
) -> None:
    """On a phone-width viewport every wrapper stays on the column and scrolls inside."""
    open_live(page, table_chat, viewport=PHONE)
    expect(page.get_by_test_id("message-bubble")).to_be_visible()
    geometry = page.evaluate(_GEOMETRY_PROBE)

    assert len(geometry["wrapperWidths"]) == 4
    # Top-level tables stay on the column; the nested one stays on its
    # indented container, so nothing grows past the column either way.
    for index, width in enumerate(geometry["wrapperWidths"]):
        if index == _NESTED_TABLE_INDEX:
            assert width <= geometry["markdownWidth"]
        else:
            assert abs(width - geometry["markdownWidth"]) <= 2
    assert geometry["widestRightEdge"] <= geometry["paneRight"] - 12
    assert geometry["scrollerOverflow"] <= 1
    # The wide tables overflow their wrappers, which scroll them in place.
    assert geometry["innerOverflow"][_WIDE_TABLE_INDEX] > 1
    assert geometry["innerOverflow"][_EXTRA_WIDE_TABLE_INDEX] > 1


def test_folded_tables_stay_reachable_inside_the_fold(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """A wide table in folded narration scrolls inside the fold instead of clipping.

    Expanded "Worked" folds clip their content, so a breakout wrapper inside one
    would park its trailing columns and controls past the fold's clipping edge
    with nothing left to scroll. Inside a fold the wrapper must stay fold-bound,
    with the table overflowing its own inner scroller so every column stays
    reachable.
    """
    chat = chat_session_contract
    page.add_init_script("localStorage.setItem('omnigent:fold-assistant-narration', 'true')")
    response_id = "table-fold-response"
    chronological = [
        message_item("table-fold-user", "user", "Summarize the run.", response_id=response_id),
        message_item(
            "table-fold-narration",
            "assistant",
            f"Progress so far:\n\n{_table_markdown(_WIDE_COLUMN_COUNT, 1)}",
            response_id=response_id,
        ),
        *tool_call_items(
            "call-table-fold",
            "shell",
            {"command": "ls"},
            "README.md\n",
            response_id=response_id,
        ),
        message_item(
            "table-fold-answer", "assistant", "The run finished cleanly.", response_id=response_id
        ),
    ]
    chat.set_items(list(reversed(chronological)))
    open_live(page, chat, viewport=WIDE)

    fold = page.get_by_test_id("turn-worked-fold")
    expect(fold).to_be_visible()
    fold.get_by_role("button", name=re.compile(r"^Worked")).click()
    fold_content = fold.locator(".turn-fold-content")
    expect(fold_content).to_be_visible()

    geometry = fold_content.evaluate(
        """(fold) => {
            const wrapper = fold.querySelector('[data-streamdown="table-wrapper"]');
            const inner = wrapper.querySelector('table').parentElement;
            const controls = wrapper.querySelector('.chat-table-actions');
            const foldRect = fold.getBoundingClientRect();
            const wrapperRect = wrapper.getBoundingClientRect();
            return {
                foldRight: foldRect.right,
                wrapperRight: wrapperRect.right,
                controlsRight: controls.getBoundingClientRect().right,
                controlsTop: controls.getBoundingClientRect().top,
                tableBottom: inner.getBoundingClientRect().bottom,
                innerOverflow: inner.scrollWidth - inner.clientWidth,
            };
        }"""
    )
    # Nothing extends past the fold's clipping edge, and the table overflows
    # its inner scroller, so the trailing columns stay reachable by scrolling.
    assert geometry["wrapperRight"] <= geometry["foldRight"] + 1
    assert geometry["controlsRight"] <= geometry["foldRight"] + 1
    assert geometry["controlsTop"] >= geometry["tableBottom"] - 1
    assert geometry["innerOverflow"] > 50

    toolbar = fold_content.locator(".chat-table-actions")
    for action, formats in (
        ("Copy table", ("Markdown", "CSV", "TSV")),
        ("Download table", ("CSV", "Markdown")),
    ):
        trigger = toolbar.get_by_role("button", name=action, exact=True)
        trigger.click()
        for name in formats:
            option = toolbar.get_by_role("button", name=name, exact=True)
            expect(option).to_be_in_viewport(ratio=1)
            bounds = box(option)
            assert bounds["y"] + bounds["height"] <= box(trigger)["y"] + 1
            option.click(trial=True)
        trigger.click()
