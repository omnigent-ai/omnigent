"""The reconnect catch-up adds only the server items a runner's history lacks, by identity."""

from __future__ import annotations

from omnigent.inner.executor import INTERRUPTION_MARKER_TEXT
from omnigent.runner.session_history import unseen_catch_up_items

_OWN = {"resp_own_1", "resp_own_failed", "cancel_own"}


def _message(
    role: str, text: str, item_id: str | None = None, response: str | None = None
) -> dict:
    item: dict = {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": text}],
    }
    if item_id is not None:
        item["id"] = item_id
    if response is not None:
        item["response_id"] = response
    return item


def _call(call_id: str, response: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "response_id": response}


def _output(call_id: str, response: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "response_id": response}


def test_drops_the_runners_own_turn_and_keeps_a_missed_message() -> None:
    # Live appends: the input carries its persisted ID; the turn output was streamed as resp_own_1.
    history = [
        _message("user", "first", "item_1"),
        {"type": "function_call", "call_id": "call_1"},
        {"type": "function_call_output", "call_id": "call_1"},
        _message("assistant", "Let me look. Found it."),
    ]
    fetched = [
        _message("user", "first", "item_1", "turn_1"),
        _message("assistant", "Let me look. ", "item_2", "resp_own_1"),
        _call("call_1", "resp_own_1"),
        _output("call_1", "resp_own_1"),
        _message("assistant", "Found it.", "item_5", "resp_own_1"),
        _message("user", "sent while offline", "item_6", "turn_2"),
    ]

    assert unseen_catch_up_items(history, fetched, _OWN) == [fetched[-1]]


def test_a_missed_message_repeating_earlier_text_is_kept() -> None:
    # "continue" before the outage, recorded without an ID; "continue" again stored offline.
    history = [_message("user", "continue"), _message("assistant", "working", "item_2")]
    fetched = [_message("user", "continue", "item_9", "turn_9")]

    assert unseen_catch_up_items(history, fetched, _OWN) == fetched


def test_identical_missed_messages_are_all_kept() -> None:
    history = [_message("assistant", "Proceed?", "item_1"), _message("user", "yes", "item_2")]
    fetched = [
        _message("user", "yes", "item_2", "turn_2"),
        _message("user", "yes", "item_3", "turn_3"),
        _message("user", "yes", "item_4", "turn_4"),
    ]

    assert unseen_catch_up_items(history, fetched, _OWN) == fetched[1:]


def test_output_from_a_response_this_runner_did_not_stream_is_kept() -> None:
    # Same text as a held reply, but another response wrote it.
    history = [_message("assistant", "Done.")]
    fetched = [_message("assistant", "Done.", "item_7", "resp_elsewhere")]

    assert unseen_catch_up_items(history, fetched, _OWN) == fetched


def test_only_recorded_kinds_of_an_own_response_are_dropped() -> None:
    # The runner never records errors or inputs it was not handed, even within its own response.
    history: list[dict] = []
    fetched = [
        {"type": "error", "id": "item_1", "response_id": "resp_own_1", "message": "boom"},
        _message("user", "steer: also check tests", "item_2", "resp_own_1"),
    ]

    assert unseen_catch_up_items(history, fetched, _OWN) == fetched


def test_a_stop_the_runner_persisted_is_not_added_again() -> None:
    history = [
        {"type": "function_call", "call_id": "call_9"},
        {"type": "function_call_output", "call_id": "call_9"},
        _message("user", INTERRUPTION_MARKER_TEXT),
    ]
    fetched = [
        _call("call_9", "cancel_own"),
        _output("call_9", "cancel_own"),
        _message("user", INTERRUPTION_MARKER_TEXT, "item_3", "cancel_own"),
    ]

    assert unseen_catch_up_items(history, fetched, _OWN) == []


def test_a_failed_attempts_partial_reply_stays_out_as_it_does_live() -> None:
    # The runner records a reply only when its response completes, reconnect or not; a
    # catch-up does not rewrite that record. The error, which no response of its own
    # recorded, is still added.
    history = [
        _message("user", "check it", "item_1"),
        {"type": "function_call", "call_id": "call_2"},
        {"type": "function_call_output", "call_id": "call_2"},
    ]
    fetched = [
        _message("assistant", "Checking", "item_2", "resp_own_failed"),
        _call("call_2", "resp_own_failed"),
        _output("call_2", "resp_own_failed"),
        {"type": "error", "id": "item_5", "response_id": "resp_own_failed", "message": "boom"},
    ]

    assert unseen_catch_up_items(history, fetched, _OWN) == [fetched[3]]
