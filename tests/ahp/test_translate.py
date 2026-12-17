"""Omnigent session items and stream events as AHP turns and actions."""

from __future__ import annotations

from typing import Any

from omnigent.ahp.protocol import SessionStatus
from omnigent.ahp.translate import (
    ChatTranslator,
    build_turns,
    is_read,
    session_summary,
    status_flags,
    working_directories,
)

SESSION = "ahp-session:/conv_1"
CHAT = "ahp-chat:/conv_1"


def _user(item_id: str, text: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "created_at": 1767225600,
    }


def _assistant(item_id: str, text: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def _types(actions: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, str]]:
    return [(channel, action["type"]) for channel, action in actions]


def test_history_groups_items_into_turns_by_user_message() -> None:
    items = [
        _user("msg_u1", "list files"),
        {
            "id": "fc_1",
            "type": "function_call",
            "call_id": "call_1",
            "name": "ls",
            "arguments": "{}",
        },
        {"id": "fo_1", "type": "function_call_output", "call_id": "call_1", "output": "a.txt"},
        _assistant("msg_a1", "One file."),
        _user("msg_u2", "thanks"),
        _assistant("msg_a2", "Welcome."),
    ]

    turns, active_turn, seed = build_turns(items, active=False)

    assert active_turn is None
    assert seed is None
    assert [turn["id"] for turn in turns] == ["msg_u1", "msg_u2"]
    assert turns[0]["message"]["text"] == "list files"
    first_parts = turns[0]["responseParts"]
    assert first_parts[0]["kind"] == "toolCall"
    assert first_parts[0]["toolCall"]["status"] == "completed"
    assert first_parts[1] == {"kind": "markdown", "id": "msg_a1", "content": "One file."}
    assert all(turn["state"] == "complete" for turn in turns)


def test_running_session_shows_its_last_turn_as_active_with_pending_approval() -> None:
    items = [_user("msg_u1", "deploy"), _assistant("msg_a1", "Checking.")]
    prompt = {
        "type": "response.elicitation_request",
        "elicitation_id": "el_1",
        "params": {"message": "Run deploy.sh?", "policy_name": "shell"},
    }

    turns, active_turn, seed = build_turns(items, active=True, pending_elicitations=[prompt])

    assert turns == []
    assert active_turn is not None
    assert active_turn["id"] == "msg_u1"
    tool_call = active_turn["responseParts"][-1]["toolCall"]
    assert tool_call["toolCallId"] == "elicitation:el_1"
    assert tool_call["status"] == "pending-confirmation"
    assert seed is not None
    assert seed.elicitations == {"el_1"}
    assert seed.message_texts == {"msg_a1": "Checking."}


def test_client_turn_streams_text_and_completes_on_idle() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_client")

    echoed_user = translator.on_event(
        {"type": "response.output_item.done", "item": _user("msg_u9", "hi")}
    )
    first = translator.on_event(
        {"type": "response.output_text.delta", "message_id": "msg_a9", "delta": "Hel"}
    )
    second = translator.on_event(
        {"type": "response.output_text.delta", "message_id": "msg_a9", "delta": "lo"}
    )
    done = translator.on_event(
        {"type": "response.output_item.done", "item": _assistant("msg_a9", "Hello")}
    )
    assert translator.status() == SessionStatus.IN_PROGRESS
    idle = translator.on_event({"type": "session.status", "status": "idle"})

    assert echoed_user == []
    assert first[0][1]["part"] == {"kind": "markdown", "id": "msg_a9", "content": "Hel"}
    assert second[0][1] == {
        "type": "chat/delta",
        "turnId": "turn_client",
        "partId": "msg_a9",
        "content": "lo",
    }
    assert done == []
    assert _types(idle) == [(CHAT, "chat/turnComplete")]
    assert idle[0][1]["turnId"] == "turn_client"
    assert translator.active_turn_id is None
    assert translator.status() == SessionStatus.IDLE


def test_turn_started_elsewhere_ends_the_previous_turn_and_starts_a_new_one() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_a")
    translator.on_event({"type": "response.output_item.done", "item": _user("msg_u1", "one")})

    actions = translator.on_event(
        {"type": "response.output_item.done", "item": _user("msg_u2", "two")}
    )

    assert _types(actions) == [(CHAT, "chat/turnComplete"), (CHAT, "chat/turnStarted")]
    assert actions[1][1]["turnId"] == "msg_u2"
    assert actions[1][1]["message"]["text"] == "two"


def test_tool_calls_run_then_complete() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")
    call = {
        "id": "fc_1",
        "type": "function_call",
        "call_id": "call_1",
        "name": "read_file",
        "arguments": '{"path": "README.md"}',
    }

    started = translator.on_event({"type": "response.output_item.done", "item": call})
    repeated = translator.on_event({"type": "response.output_item.done", "item": call})
    finished = translator.on_event(
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call_output", "call_id": "call_1", "output": "# Title"},
        }
    )

    assert _types(started) == [
        (CHAT, "chat/toolCallStart"),
        (CHAT, "chat/toolCallReady"),
        (CHAT, "chat/activityChanged"),
        (SESSION, "session/activityChanged"),
    ]
    assert started[1][1]["confirmed"] == "not-needed"
    # The session list shows what the session is doing.
    assert started[3][1]["activity"] == "Running read_file"
    assert repeated == []
    assert _types(finished) == [
        (CHAT, "chat/toolCallComplete"),
        (CHAT, "chat/activityChanged"),
        (SESSION, "session/activityChanged"),
    ]
    assert finished[0][1]["toolCallId"] == "call_1"
    assert "activity" not in finished[2][1]


def test_approval_prompt_needs_input_until_answered_elsewhere() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")

    requested = translator.on_event(
        {
            "type": "response.elicitation_request",
            "elicitation_id": "el_1",
            "params": {"message": "Allow network access?", "policy_name": "network"},
        }
    )
    assert translator.status() == SessionStatus.INPUT_NEEDED
    resolved = translator.on_event(
        {"type": "response.elicitation_resolved", "elicitation_id": "el_1", "action": "accept"}
    )

    assert _types(requested) == [
        (CHAT, "chat/toolCallStart"),
        (CHAT, "chat/toolCallReady"),
        (SESSION, "session/inputNeededSet"),
        (CHAT, "chat/activityChanged"),
        (SESSION, "session/activityChanged"),
    ]
    assert requested[2][1]["request"]["id"] == "el_1"
    assert requested[4][1]["activity"] == "Waiting for approval"
    assert _types(resolved) == [
        (CHAT, "chat/toolCallConfirmed"),
        (CHAT, "chat/toolCallComplete"),
        (SESSION, "session/inputNeededRemoved"),
        (CHAT, "chat/activityChanged"),
        (SESSION, "session/activityChanged"),
    ]
    assert resolved[0][1]["approved"] is True
    assert translator.status() == SessionStatus.IN_PROGRESS


def test_client_answer_clears_the_prompt_once() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")
    translator.on_event(
        {"type": "response.elicitation_request", "elicitation_id": "el_1", "params": {}}
    )

    answered = translator.answer_elicitation("el_1", approved=False)
    echoed_back = translator.on_event(
        {"type": "response.elicitation_resolved", "elicitation_id": "el_1", "action": "decline"}
    )

    assert _types(answered) == [
        (SESSION, "session/inputNeededRemoved"),
        (CHAT, "chat/activityChanged"),
        (SESSION, "session/activityChanged"),
    ]
    assert echoed_back == []


def test_failure_ends_the_turn_with_an_error() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")

    actions = translator.on_event(
        {"type": "session.status", "status": "failed", "error": {"message": "model unavailable"}}
    )

    assert _types(actions) == [(CHAT, "chat/error")]
    assert actions[0][1]["part"]["error"]["message"] == "model unavailable"
    assert translator.status() == SessionStatus.ERROR


def test_interrupt_cancels_the_turn_and_title_changes_reach_the_session() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")

    cancelled = translator.on_event({"type": "session.interrupted"})
    titled = translator.on_event({"type": "session.title", "title": "Fix the build"})

    assert _types(cancelled) == [(CHAT, "chat/turnCancelled")]
    assert titled == [(SESSION, {"type": "session/titleChanged", "title": "Fix the build"})]


def test_status_flags_map_session_states() -> None:
    assert status_flags("idle", pending_elicitations=0) == SessionStatus.IDLE
    assert status_flags("running", pending_elicitations=0) == SessionStatus.IN_PROGRESS
    assert status_flags("running", pending_elicitations=1) == SessionStatus.INPUT_NEEDED
    assert status_flags("failed", pending_elicitations=0) & SessionStatus.ERROR


def test_reply_streamed_without_a_message_id_shows_once() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")

    streamed = translator.on_event({"type": "response.output_text.delta", "delta": "Hi "})
    streamed += translator.on_event({"type": "response.output_text.delta", "delta": "there"})
    finished = translator.on_event(
        {"type": "response.output_item.done", "item": _assistant("msg_a1", "Hi there, friend!")}
    )
    repeated = translator.on_event(
        {"type": "response.output_item.done", "item": _assistant("msg_a1", "Hi there, friend!")}
    )

    part_id = streamed[0][1]["part"]["id"]
    assert _types(streamed) == [(CHAT, "chat/responsePart"), (CHAT, "chat/delta")]
    assert finished == [
        (
            CHAT,
            {"type": "chat/delta", "turnId": "turn_1", "partId": part_id, "content": ", friend!"},
        )
    ]
    assert repeated == []


def test_text_after_a_tool_call_starts_a_new_part() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")
    translator.on_event({"type": "response.output_text.delta", "delta": "Checking."})
    translator.on_event(
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
        }
    )

    after = translator.on_event({"type": "response.output_text.delta", "delta": "Done."})

    assert _types(after) == [(CHAT, "chat/responsePart")]
    assert after[0][1]["part"]["content"] == "Done."


def test_items_before_the_first_message_that_show_nothing_make_no_turn() -> None:
    system = {"id": "sys_1", "type": "message", "role": "system", "content": []}

    turns, _, _ = build_turns([system, _user("msg_u1", "hello")], active=False)

    assert [turn["id"] for turn in turns] == ["msg_u1"]


def test_session_folder_becomes_its_working_directory() -> None:
    row = {"id": "conv_1", "status": "idle", "created_at": 1767225600}

    with_folder = session_summary(
        {**row, "workspace": "/Users/dev/My Project"}, uri=SESSION, chat=CHAT, provider="ag_1"
    )
    without = session_summary(row, uri=SESSION, chat=CHAT, provider="ag_1")

    assert with_folder["workingDirectories"] == ["file:///Users/dev/My%20Project"]
    assert "workingDirectories" not in without
    assert working_directories("C:\\work\\repo") == ["file:///C:/work/repo"]
    assert working_directories("https://github.com/example/repo") is None
    assert working_directories("relative/path") is None


def test_completed_response_reports_token_usage_on_the_turn() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")
    completed = {
        "type": "response.completed",
        "response": {
            "usage": {
                "input_tokens": 1200,
                "output_tokens": 80,
                "cache_read_input_tokens": 1000,
                "model": "claude-sonnet-4-6",
            }
        },
    }

    usage = translator.on_event(completed)
    translator.on_event({"type": "session.status", "status": "idle"})
    after_turn = translator.on_event(completed)

    assert usage == [
        (
            CHAT,
            {
                "type": "chat/usage",
                "turnId": "turn_1",
                "usage": {
                    "inputTokens": 1200,
                    "outputTokens": 80,
                    "cacheReadTokens": 1000,
                    "model": "claude-sonnet-4-6",
                },
            },
        )
    ]
    assert after_turn == []


def test_unread_follows_the_web_rule() -> None:
    seen = {"status": "idle", "updated_at": 100, "viewer_last_seen": 100}

    assert is_read(seen)
    assert not is_read({**seen, "updated_at": 101})
    assert not is_read({**seen, "viewer_unread": True})
    assert is_read({**seen, "updated_at": 101, "status": "running"})
    assert is_read({"status": "idle", "updated_at": 101})
    flags = session_summary(
        {**seen, "id": "conv_1", "archived": True}, uri=SESSION, chat=CHAT, provider="ag_1"
    )["status"]
    assert flags & SessionStatus.IS_READ
    assert flags & SessionStatus.IS_ARCHIVED


def test_system_notes_are_not_shown_as_user_messages() -> None:
    note = _user("msg_n1", "[System: model changed to haiku]")

    turns, _, _ = build_turns([note, _user("msg_u1", "hi")], active=False)

    assert turns[0]["message"] == {
        "text": "Model changed to haiku",
        "origin": {"kind": "systemNotification"},
        "_meta": {"vscode.chat.systemInitiatedLabel": "Model changed to haiku"},
    }
    assert turns[1]["message"] == {"text": "hi", "origin": {"kind": "user"}}


def _consumed(item_id: str, text: str, *, is_meta: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    if is_meta:
        data["is_meta"] = True
    return {
        "type": "session.input.consumed",
        "data": {"item_id": item_id, "type": "message", "data": data},
    }


def test_a_system_note_during_a_turn_joins_that_turn() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.client_started_turn("turn_1")

    note = translator.on_event(_consumed("msg_n1", "[System: model changed to haiku]"))
    echo = translator.on_event(_consumed("msg_u1", "hi"))
    again = translator.on_event(_consumed("msg_u1", "hi"))
    hidden = translator.on_event(_consumed("msg_h1", "skill text", is_meta=True))

    assert note == [
        (
            CHAT,
            {
                "type": "chat/responsePart",
                "turnId": "turn_1",
                "part": {"kind": "systemNotification", "content": "Model changed to haiku"},
            },
        )
    ]
    # The user's own message is still recognized as the client's turn.
    assert echo == []
    assert again == []
    assert hidden == []


def test_messages_already_shown_are_not_repeated() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)
    translator.mark_shown(["msg_old"])

    assert translator.on_event(_consumed("msg_old", "from the snapshot")) == []


def test_a_message_from_another_client_starts_a_turn() -> None:
    translator = ChatTranslator(SESSION, CHAT, None)

    actions = translator.on_event(_consumed("msg_w1", "sent from the web"))

    assert _types(actions) == [(CHAT, "chat/turnStarted")]
    assert actions[0][1]["turnId"] == "msg_w1"
    assert actions[0][1]["message"] == {"text": "sent from the web", "origin": {"kind": "user"}}


def test_a_wake_notice_drops_the_agent_instruction() -> None:
    text = (
        "[System: sub-agent researcher/auth finished (completed) — 1 result waiting in inbox. "
        "Call sys_read_inbox to collect.]"
    )

    turns, _, _ = build_turns([_user("msg_n1", text)], active=False)

    assert turns[0]["message"]["text"] == (
        "Sub-agent researcher/auth finished (completed) — 1 result waiting in inbox."
    )


def test_an_empty_system_note_keeps_its_text() -> None:
    turns, _, _ = build_turns([_user("msg_n1", "[System: ]")], active=False)

    assert turns[0]["message"] == {"text": "[System: ]", "origin": {"kind": "systemNotification"}}
