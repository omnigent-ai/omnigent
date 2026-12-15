"""The reconnect catch-up adds only the server items a runner's history lacks."""

from __future__ import annotations

from omnigent.runner.session_history import unseen_catch_up_items


def _message(role: str, text: str, item_id: str | None = None) -> dict:
    item: dict = {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": text}],
    }
    if item_id is not None:
        item["id"] = item_id
    return item


def _call(call_id: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": "read", "arguments": "{}"}


def _output(call_id: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": "ok"}


def test_drops_the_runners_own_turn_and_keeps_a_missed_message() -> None:
    # Live appends: the input carries its persisted ID; the reply has none.
    history = [
        _message("user", "first", "item_1"),
        _call("call_1"),
        _output("call_1"),
        _message("assistant", "done"),
    ]
    fetched = [
        _message("user", "first", "item_1"),
        _call("call_1"),
        _output("call_1"),
        _message("assistant", "done", "item_4"),
        _message("user", "sent while offline", "item_5"),
    ]

    assert unseen_catch_up_items(history, fetched) == [fetched[-1]]


def test_assistant_text_split_around_a_tool_call_matches_the_merged_reply() -> None:
    # The runner keeps one reply; the server stored the text before the tool call apart.
    history = [_call("call_1"), _output("call_1"), _message("assistant", "Let me look. Found it.")]
    fetched = [
        _message("assistant", "Let me look. ", "item_1"),
        _call("call_1"),
        _output("call_1"),
        _message("assistant", "Found it.", "item_4"),
    ]

    assert unseen_catch_up_items(history, fetched) == []


def test_each_held_item_matches_once() -> None:
    history = [_message("user", "yes"), _message("assistant", "ok")]
    fetched = [
        _message("user", "yes", "item_1"),
        _message("assistant", "ok", "item_2"),
        _message("user", "yes", "item_3"),
        _message("assistant", "ok", "item_4"),
    ]

    assert unseen_catch_up_items(history, fetched) == fetched[2:]


def test_items_from_a_history_load_match_by_id_only() -> None:
    # A loaded message carries its server ID, so another message with its text is new.
    history = [_message("user", "again", "item_1")]
    fetched = [_message("user", "again", "item_2"), {"type": "error", "message": "boom"}]

    assert unseen_catch_up_items(history, fetched) == fetched


def test_a_missed_message_repeating_text_from_before_the_cursor_is_kept() -> None:
    # "continue" before the outage, recorded without an ID; the loaded reply marks the
    # cursor. The "continue" stored during the outage is new and must start a turn.
    history = [
        _message("user", "continue"),
        _message("assistant", "working", "item_2"),
    ]
    fetched = [_message("user", "continue", "item_9")]

    assert unseen_catch_up_items(history, fetched) == fetched


def test_identical_missed_messages_are_not_collapsed() -> None:
    # One live "yes" since the cursor (recorded without an ID), then two more stored offline.
    history = [_message("assistant", "Proceed?", "item_1"), _message("user", "yes")]
    fetched = [
        _message("user", "yes", "item_2"),
        _message("user", "yes", "item_3"),
        _message("user", "yes", "item_4"),
    ]

    assert unseen_catch_up_items(history, fetched) == fetched[1:]


def test_items_matched_by_an_earlier_scan_are_not_matched_again() -> None:
    # Scan 1: the runner's live "yes" and "Done." are the server's first turn.
    history = [_message("user", "yes"), _message("assistant", "Done.")]
    first_scan = [_message("user", "yes", "item_1"), _message("assistant", "Done.", "item_2")]
    assert unseen_catch_up_items(history, first_scan) == []

    # Scan 2, after another outage: the same texts arrive again as new items.
    second_scan = [
        _message("user", "yes", "item_3"),
        _message("user", "Continue", "item_4"),
        _message("assistant", "Done.", "item_5"),
    ]
    assert unseen_catch_up_items(history, second_scan) == second_scan


def test_a_failed_attempts_partial_reply_is_not_matched_to_a_later_reply() -> None:
    # The first attempt streamed "Checking" and failed; its partial text is on the server.
    # The retry's reply, held without an ID, repeats that text.
    history = [
        _message("user", "first", "u2"),
        _message("user", "retry", "u3"),
        _message("assistant", "Checking the logs. Done."),
    ]
    fetched = [
        _message("assistant", "Checking", "a2"),
        {"type": "error", "message": "boom"},
        _message("user", "retry", "u3"),
        _message("assistant", "Checking the logs. Done.", "a3"),
    ]

    assert unseen_catch_up_items(history, fetched) == fetched[:2]
