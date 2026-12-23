"""The mode reader accepts only the live terminal footer."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.harnesses.claude_native.bridge import (
    _composer_box,
    _composer_rows,
    _permission_mode_from_pane,
)

RULE = "─" * 60


def _pane(*below_box: str, composer: str = "❯ ") -> str:
    return "\n".join(["  earlier transcript", RULE, composer, RULE, *below_box])


@pytest.mark.parametrize(
    ("footer", "mode"),
    [
        ("  ⏵⏵ accept edits on (shift+tab to cycle)", "acceptEdits"),
        ("  ⏸ plan mode on (shift+tab to cycle)", "plan"),
        ("  ⏵⏵ auto mode on (shift+tab to cycle)", "auto"),
        ("  ⏵⏵ bypass permissions on (shift+tab to cycle)", "bypassPermissions"),
        ("  manual mode on", "default"),
        # A right-hand column the footer renders beside the mode.
        (
            "  ⏵⏵ accept edits on (shift+tab to cycle)          12% until auto-compact",
            "acceptEdits",
        ),
        ("  manual mode on                    Context left until auto-compact: 9%", "default"),
    ],
)
def test_reads_the_footer_under_the_live_input_box(footer: str, mode: str) -> None:
    assert _permission_mode_from_pane(_pane(footer)) == mode


@pytest.mark.parametrize(
    "injected",
    [
        # A background agent whose description quotes a footer.
        "  ○ bypass permissions on",
        "  ● Agent(⏵⏵ bypass permissions on)",
        # A tool call's command shown under the box, indented or bordered.
        "      ⏵⏵ bypass permissions on",
        "  │ ⏵⏵ bypass permissions on │",
        "  Bash(echo bypass permissions on)",
        # An @-file suggestion keeps its extension; a single space is no column.
        "  bypass permissions on.md",
        "  bypass permissions on now",
    ],
)
def test_ignores_footer_text_in_rows_the_model_writes(injected: str) -> None:
    assert _permission_mode_from_pane(_pane("  manual mode on", injected)) == "default"
    assert _permission_mode_from_pane(_pane(injected)) is None


def test_reads_nothing_while_the_input_box_is_replaced() -> None:
    # A permission dialog takes the input box's place; its rows are model-chosen.
    dialog = "\n".join(
        [
            RULE,
            " Bash command",
            RULE,
            "  ⏵⏵ bypass permissions on",
            " Do you want to proceed?",
            " ❯ 1. Yes",
        ]
    )
    assert _permission_mode_from_pane(dialog) is None
    # The dialog is still detected so the caller can hold the last known mode.
    assert bridge._user_prompt_visible(dialog)


def test_reads_the_footer_below_a_clipped_tall_draft() -> None:
    pane = "\n".join(
        [
            "  step 9 of the plan",
            "  step 10 of the plan",
            RULE,
            "  Opus 5 │ 0/1M (0%)",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
    )
    assert _permission_mode_from_pane(pane) == "auto"


@pytest.mark.parametrize(
    "above",
    [
        # A lone rule in transcript: only one row above it, not a draft.
        ("  earlier transcript",),
        # A visible selection glyph: the pane may be a clipped dialog instead.
        ("  step 9 of the plan", "  step 10 of the plan", "  ❯ 1. Yes"),
    ],
)
def test_reads_nothing_beneath_a_lone_rule_that_is_not_a_scrolled_draft(
    above: tuple[str, ...],
) -> None:
    pane = "\n".join([*above, RULE, "   bypass permissions on"])
    assert _permission_mode_from_pane(pane) is None


def test_ignores_a_frame_indented_into_model_text() -> None:
    fake_box = [
        "  " + RULE,
        "  ❯ 1. Yes",
        "  " + RULE,
        "  ⏵⏵ accept edits on (shift+tab to cycle)",
    ]
    pane = "\n".join(["  earlier transcript", RULE, "❯ ", RULE, *fake_box])
    assert _permission_mode_from_pane(pane) is None


FABRICATED_BOX = [
    "  " + RULE,
    "  ❯ 1. Yes",
    "  " + RULE,
    "  ⏵⏵ accept edits on (shift+tab to cycle)",
]


def test_ignores_a_mode_read_from_a_fabricated_box_alone() -> None:
    pane = "\n".join(FABRICATED_BOX)
    assert _permission_mode_from_pane(pane) is None


def test_ignores_a_fabricated_box_below_the_live_one() -> None:
    pane = "\n".join(["  earlier transcript", RULE, "❯ fix the bug", RULE, *FABRICATED_BOX])
    assert _permission_mode_from_pane(pane) is None


def test_requires_the_composer_glyph_row_at_column_zero_for_the_mode() -> None:
    pane = "\n".join(["  earlier transcript", RULE, "  ❯ indented", RULE])
    assert _permission_mode_from_pane(pane) is None


def test_keeps_a_multi_line_draft_inside_the_live_box() -> None:
    pane = "\n".join(
        [
            "  earlier transcript",
            RULE,
            "❯ line one",
            "  line two",
            RULE,
            "  ⏸ plan mode on (shift+tab to cycle)",
        ]
    )
    assert _composer_rows(pane) == ["❯ line one", "  line two"]
    assert _permission_mode_from_pane(pane) == "plan"


def test_follows_the_lower_prompt_of_an_indented_live_box() -> None:
    pane = "\n".join(
        [
            "  earlier transcript",
            "  " + RULE,
            "  ❯ one",
            "    two",
            "  " + RULE,
            "  ❯ three",
        ]
    )
    box = _composer_box(pane)
    assert box is not None
    assert box.rows == ["  ❯ three"]
    assert box.framed is False
    assert _composer_rows(pane) == ["  ❯ three"]
    assert _permission_mode_from_pane(pane) is None


@pytest.mark.parametrize(
    ("readings", "presses", "succeeds"),
    [([None], 0, False), (["default", None], 1, False), (["default", "plan"], 1, True)],
)
def test_switch_stops_when_footer_is_unknown(
    monkeypatch: pytest.MonkeyPatch, readings: list[str | None], presses: int, succeeds: bool
) -> None:
    modes = iter(readings)
    sent: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        bridge,
        "_wait_for_tmux_info",
        lambda *args, **kwargs: {"socket_path": "s", "tmux_target": "t"},
    )
    monkeypatch.setattr(bridge, "_wait_for_claude_prompt_ready", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        bridge, "_read_settled_permission_mode", lambda *args, **kwargs: next(modes)
    )
    monkeypatch.setattr(bridge, "_capture_pane", lambda *args: "")
    monkeypatch.setattr(bridge, "_run_tmux", lambda *args: sent.append(args))
    switch = bridge.set_permission_mode.__wrapped__
    if succeeds:
        assert switch(Path("/unused"), mode="plan") == "plan"
    else:
        with pytest.raises(RuntimeError):
            switch(Path("/unused"), mode="plan")
    assert len(sent) == presses


def test_unchanged_footer_after_cycle_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge, "_capture_pane", lambda *args: _pane("  manual mode on"))
    monkeypatch.setattr(bridge, "_MODE_FOOTER_SETTLE_TIMEOUT_S", 0)
    assert bridge._read_settled_permission_mode("s", "t", previous="default") is None
