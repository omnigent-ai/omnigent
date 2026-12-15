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
