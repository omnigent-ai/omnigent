"""An input box drawn inside a dialog's preview doesn't hide the dialog."""

from __future__ import annotations

import pytest

from omnigent.harnesses.claude_native import bridge

RULE = "─" * 32
PREVIEW_RULE = "   " + "─" * 24


def _permission_dialog(preview: list[str]) -> str:
    return "\n".join(
        [
            RULE,
            " Bash command",
            "",
            *preview,
            "",
            " Do you want to proceed?",
            " ❯ 1. Yes",
            "   2. Yes, and don't ask again for this command",
            "   3. No, and tell Claude what to do differently (esc)",
            "",
            " Esc to cancel",
        ]
    )


def _mounted_composer(*rows: str) -> str:
    return "\n".join(["● Done.", "", RULE, *rows, RULE, "  ⏸ manual mode on"])


def test_box_drawn_in_preview_keeps_dialog_pending() -> None:
    pane = _permission_dialog(["   echo ok", PREVIEW_RULE, "   ❯ ", PREVIEW_RULE])

    # Indented preview rules are ignored when the dialog's column-0 top rule is on screen.
    assert bridge._composer_row(pane) is None
    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_column_zero_box_drawn_in_preview_keeps_dialog_pending_and_hides_input_box() -> None:
    pane = _permission_dialog(["   echo ok", RULE, "   ❯ ", RULE])

    assert bridge._composer_row(pane) is not None
    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_box_drawn_in_preview_with_moved_selector_keeps_dialog_pending() -> None:
    pane = (
        _permission_dialog(["   echo ok", PREVIEW_RULE, "   ❯ ", PREVIEW_RULE])
        .replace(" ❯ 1. Yes", "   1. Yes")
        .replace("   3. No,", " ❯ 3. No,")
    )

    assert bridge._user_prompt_visible(pane) is True


def test_plain_permission_dialog_is_still_pending() -> None:
    assert bridge._user_prompt_visible(_permission_dialog(["   echo ok"])) is True


def test_mounted_composer_is_not_a_pending_prompt() -> None:
    assert bridge._user_prompt_visible(_mounted_composer("❯ ")) is False


def test_draft_quoting_dialog_wording_is_not_a_pending_prompt() -> None:
    pane = _mounted_composer("❯ 1. Yes, and don't ask again", "  Do you want to proceed?")

    assert bridge._user_prompt_visible(pane) is False


def test_transcript_dialog_wording_above_composer_is_not_a_pending_prompt() -> None:
    pane = "\n".join(
        [" Do you want to proceed?", " ❯ 1. Yes", "   2. No", "", _mounted_composer("❯ ")]
    )

    assert bridge._user_prompt_visible(pane) is False


def test_clipped_draft_starting_with_a_number_is_not_a_pending_prompt() -> None:
    # A pane too short for the closing rule: the box runs to the bottom of the pane.
    pane = "\n".join(["● Done.", RULE, "❯ 1. first step", "  2. second step"])

    assert bridge._composer_row(pane) is not None
    assert bridge._user_prompt_visible(pane) is False


def test_capped_draft_dialog_wording_is_not_a_permission_prompt() -> None:
    more_rule = f"─── ↑ 2 more {'─' * 16}"
    pane = f"{RULE}\n❯ old transcript echo\n{more_rule}\n  Do you want to merge it?\n{RULE}\n"

    assert bridge._user_prompt_visible(pane) is False


def test_consent_dialog_headline_is_read_past_a_box_drawn_in_it() -> None:
    pane = "\n".join(
        [
            RULE,
            " New MCP server found in this project: srv0",
            PREVIEW_RULE,
            "   ❯ ",
            PREVIEW_RULE,
            " ❯ 1. Use this MCP server",
            "   2. Continue without using this MCP server",
            " Enter to confirm · Esc to cancel",
        ]
    )

    assert bridge._terminal_dialog_headline(pane) is not None


def _file_dialog(header: str, question: str, preview: list[str]) -> str:
    return "\n".join(
        [
            RULE,
            f" {header}",
            "",
            *preview,
            "",
            f" {question}",
            " ❯ 1. Yes",
            "   2. Yes, allow all edits during this session (shift+tab)",
            "   3. No, and tell Claude what to do differently (esc)",
            "",
            " Esc to cancel",
        ]
    )


def test_box_drawn_in_a_write_preview_keeps_the_create_file_dialog_pending() -> None:
    # Indented preview rules are excluded by column-0 frame anchoring; dialog stays pending.
    preview = ["   notes.md", "   # Notes", PREVIEW_RULE, "   ❯ ", PREVIEW_RULE]
    pane = _file_dialog("Create file", "Do you want to create notes.md?", preview)

    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_box_drawn_in_an_edit_diff_keeps_the_edit_dialog_pending() -> None:
    preview = [
        "   app.py",
        "   12 -    pass",
        "   12 + " + PREVIEW_RULE.strip(),
        "   13 + ❯ ",
        "   14 + " + PREVIEW_RULE.strip(),
    ]
    pane = _file_dialog("Edit file", "Do you want to make this edit to app.py?", preview)

    assert bridge._user_prompt_visible(pane) is True


@pytest.mark.parametrize(
    "footer",
    [
        "  ☐ Do you want to rename the module?",  # a status-line todo
        "  ⎿ Task: Do you want to keep the old API?",  # a sub-agent row
        "  bck-i-search: Do you want to",  # the history-search query
    ],
)
def test_footer_with_dialog_wording_below_a_closed_box_is_not_a_pending_prompt(
    footer: str,
) -> None:
    pane = "\n".join(["● Done.", "", RULE, "❯ ", RULE, "  ⏸ manual mode on", footer])

    assert bridge._user_prompt_visible(pane) is False


def test_permission_question_with_options_below_a_closed_box_is_pending() -> None:
    # No selector row survives the capture, but the question and its numbered options do.
    pane = "\n".join(
        [
            RULE,
            " Bash command",
            PREVIEW_RULE,
            "   ❯ ",
            PREVIEW_RULE,
            " Do you want to proceed?",
            "   1. Yes",
            "   2. No",
        ]
    )

    assert bridge._user_prompt_visible(pane) is True


def test_scrolled_box_drawn_in_a_preview_keeps_the_dialog_pending() -> None:
    preview = [
        "   echo ok",
        f"   ─── ↑ 3 more {'─' * 12}",
        "     step 9",
        "     step 10",
        PREVIEW_RULE,
    ]
    pane = _permission_dialog(preview)

    assert bridge._user_prompt_visible(pane) is True


def test_shell_mode_box_drawn_in_a_preview_keeps_the_dialog_pending() -> None:
    pane = _permission_dialog(["   echo ok", PREVIEW_RULE, "   ! ls", PREVIEW_RULE])

    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_clipped_box_forced_by_content_needs_the_selector() -> None:
    # Two rules then a glyph row read as a box clipped at the pane's bottom; only a selected
    # option row below the glyph row marks a dialog there.
    unselected = "\n".join(
        [RULE, " Bash command", RULE, "❯ ", " Do you want to proceed?", "   1. Yes"]
    )
    selected = unselected.replace("   1. Yes", " ❯ 1. Yes")

    assert bridge._user_prompt_visible(unselected) is False
    assert bridge._user_prompt_visible(selected) is True


def test_a_pending_dialog_refuses_delivery_before_anything_is_typed() -> None:
    pane = _permission_dialog(["   echo ok", PREVIEW_RULE, "   ❯ ", PREVIEW_RULE])

    with pytest.raises(bridge.ClaudeUserPromptPending) as raised:
        bridge._raise_if_user_prompt_pending(None, pane, nothing_typed=True)

    assert raised.value.nothing_typed is True


def test_billing_prompt_check_still_defers_to_a_mounted_composer() -> None:
    pane = _mounted_composer("❯ ")

    assert (
        bridge._auto_mode_billing_prompt_matches(pane, bridge._AUTO_MODE_BILLING_CONSENT) is False
    )


def test_indented_box_below_selected_option_in_ask_user_question_stays_pending() -> None:
    pane = "\n".join(
        [
            RULE,
            " Which option do you want?",
            " ❯ 1. First choice",
            "   2. Second choice",
            "     " + "─" * 24,
            "     ❯ ",
            "     " + "─" * 24,
            " Enter to select · Esc to cancel",
        ]
    )

    assert bridge._composer_row(pane) is None
    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_column_zero_box_below_selected_option_in_ask_user_question_stays_pending() -> None:
    pane = "\n".join(
        [
            RULE,
            " Which option do you want?",
            " ❯ 1. First choice",
            "   2. Second choice",
            RULE,
            "❯ ",
            RULE,
            " Enter to select · Esc to cancel",
        ]
    )

    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_column_zero_box_below_selected_option_in_permission_dialog_stays_pending() -> None:
    pane = "\n".join(
        [
            RULE,
            " Do you want to proceed?",
            " ❯ 1. Yes",
            "   2. Option with wrapped box",
            RULE,
            "❯ ",
            RULE,
            " Esc to cancel",
        ]
    )

    assert bridge.claude_pane_input_box_shown(pane) is False
    assert bridge._user_prompt_visible(pane) is True


def test_indented_frame_after_earlier_rule_is_still_the_input_box() -> None:
    # An indented box below scrollback is the mounted input box: no dialog chrome sits outside it.
    pane = "──────\nold output\n  ──────\n  ❯ one\n    ──────\n    four\n  ──────\n"

    assert bridge._composer_box(pane) == bridge._ComposerBox(
        ["  ❯ one", "    ──────", "    four"], framed=True
    )
    assert bridge._composer_row(pane) == "  ❯ one"


@pytest.mark.parametrize(
    "footer_rows",
    [
        ["  Enter to select · Esc to cancel"],
        ["  Enter to select", "  Esc to cancel"],
        ["  ⎿ Enter to submit · Esc to cancel"],
    ],
    ids=["one-row", "split-across-rows", "sub-agent-row"],
)
def test_footer_hints_quoted_under_a_live_box_are_not_a_pending_prompt(
    footer_rows: list[str],
) -> None:
    pane = "\n".join(["● Done.", "", RULE, "❯ ", RULE, "  ⏸ manual mode on", *footer_rows])

    assert bridge._user_prompt_visible(pane) is False
