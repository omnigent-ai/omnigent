"""Candidate Claude Stops retain caps until an exact next-input receipt."""

import json
import os
import threading

import pytest

from omnigent.harnesses.claude_native import bridge, hook
from omnigent.harnesses.claude_native.input_completion import ClaudeInputBoundaries
from omnigent.runner.native_input_completion import (
    NATIVE_INPUT_CANDIDATE,
    NATIVE_INPUT_END,
    NativeInputCompletions,
)


def append(path, role, text, **extra):
    offset = path.stat().st_size if path.exists() else 0
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": role,
                    "uuid": str(offset),
                    "message": {"role": role, "content": [{"type": "text", "text": text}]},
                    **extra,
                }
            )
            + "\n"
        )
    return offset


def test_between_polls_a_stop_cannot_clear_the_next_input(tmp_path):
    path = tmp_path / "transcript.jsonl"
    a = append(path, "user", "A")
    append(path, "assistant", "A done")
    anchor = bridge._offset_after_last_main_reply(str(path))
    b = append(path, "user", "B")
    forwarder, runner = ClaudeInputBoundaries(), NativeInputCompletions()
    runner.expect_claude("session", "a" * 32)
    runner.expect_claude("session", "b" * 32)
    assert runner.claude_receipt("session", "a" * 32, forwarder.receipt(str(path), a)) == []
    assert runner.claude_receipt("session", "b" * 32, forwarder.receipt(str(path), b)) == []
    events = runner.claude_candidate("session", forwarder.candidate(str(path), anchor))
    assert events[0]["type"] == NATIVE_INPUT_CANDIDATE
    assert events[0]["input_ids"] == ["a" * 32]
    assert events[1] == {"type": NATIVE_INPUT_END, "input_stable_id": events[0]["marker"]}
    append(path, "assistant", "B done")
    own_end = runner.claude_candidate(
        "session", forwarder.candidate(str(path), bridge._offset_after_last_main_reply(str(path)))
    )
    assert len(own_end) == 1 and own_end[0]["input_ids"] == ["b" * 32]
    # A candidate keeps B capped; the next consumed user line confirms it.
    c = append(path, "user", "C")
    confirmed = runner.claude_receipt("session", "c" * 32, forwarder.receipt(str(path), c))
    assert confirmed == [{"type": NATIVE_INPUT_END, "input_stable_id": own_end[0]["marker"]}]

    runner.expect_claude("session", "c" * 32)
    runner.claude_receipt("session", "c" * 32, forwarder.receipt(str(path), c))
    append(path, "assistant", "C done")
    anchor = bridge._offset_after_last_main_reply(str(path))
    [candidate] = runner.claude_candidate("session", forwarder.candidate(str(path), anchor))
    assert candidate["input_ids"] == ["c" * 32]
    # A task notification is a user line but has no exact consumed-input receipt.
    append(path, "user", "<task-notification>Finished</task-notification>")
    assert runner.claude_candidate("session", forwarder.candidate(str(path), anchor)) == []
    assert runner.pending("session")
    later_input = append(path, "user", "Next prompt")
    assert (
        runner.claude_receipt("session", "d" * 32, forwarder.receipt(str(path), later_input)) == []
    )
    assert runner.pending("session")


@pytest.mark.parametrize("feedback_before_stop", [True, False])
def test_parallel_blocking_feedback_prevents_confirmation(tmp_path, feedback_before_stop):
    path = tmp_path / "transcript.jsonl"
    a = append(path, "user", "A")
    absorbed = append(path, "user", "Absorbed input")
    append(path, "assistant", "Candidate answer")
    anchor = bridge._offset_after_last_main_reply(str(path))
    if feedback_before_stop:
        append(path, "user", "Stop hook feedback: continue", isMeta=True)
    forwarder, runner = ClaudeInputBoundaries(), NativeInputCompletions()
    for input_id, offset in (("a" * 32, a), ("b" * 32, absorbed)):
        runner.expect_claude("session", input_id)
        runner.claude_receipt("session", input_id, forwarder.receipt(str(path), offset))
    [candidate] = runner.claude_candidate("session", forwarder.candidate(str(path), anchor))
    assert set(candidate["input_ids"]) == {"a" * 32, "b" * 32}
    if not feedback_before_stop:
        append(path, "user", "Stop hook feedback: continue", isMeta=True)
    append(path, "assistant", "Actual answer")
    later_anchor = bridge._offset_after_last_main_reply(str(path))
    next_input = append(path, "user", "Next prompt")
    assert (
        runner.claude_receipt("session", "c" * 32, forwarder.receipt(str(path), next_input)) == []
    )
    replacement = runner.claude_candidate("session", forwarder.candidate(str(path), later_anchor))
    assert replacement[0]["input_ids"] == [candidate["marker"]]
    assert replacement[1] == {
        "type": NATIVE_INPUT_END,
        "input_stable_id": replacement[0]["marker"],
    }


@pytest.mark.parametrize("variant", ["old", "active", "blocked", "subagent"])
def test_only_a_new_unblocked_parent_stop_has_an_anchor(tmp_path, monkeypatch, variant):
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path)
    path = tmp_path / "transcript.jsonl"
    append(path, "user", "A")
    append(path, "assistant", "done")
    payload = {
        "hook_event_name": "SubagentStop" if variant == "subagent" else "Stop",
        "session_id": "claude-parent",
        "transcript_path": str(path),
    }
    if variant == "active":
        payload["stop_hook_active"] = True
    if variant == "blocked":
        payload["decision"] = "block"
    directory = tmp_path / "bridge"
    directory.mkdir()
    from omnigent.native.input_completion import ARMED_MARKER

    (directory / ARMED_MARKER).touch()
    if variant == "old":
        bridge.record_hook_event(directory, payload)
    else:
        hook.record_hook_payload(directory, payload)
    records = bridge.read_hook_events_since_with_position(directory, 0).records
    assert records[-1].completion_anchor is None


def test_a_restart_or_changed_transcript_cannot_confirm_a_candidate(tmp_path):
    path = tmp_path / "transcript.jsonl"
    a = append(path, "user", "A")
    append(path, "assistant", "done")
    anchor = bridge._offset_after_last_main_reply(str(path))
    forwarder, runner = ClaudeInputBoundaries(), NativeInputCompletions()
    runner.expect_claude("session", "a" * 32)
    runner.claude_receipt("session", "a" * 32, forwarder.receipt(str(path), a))
    [candidate] = runner.claude_candidate("session", forwarder.candidate(str(path), anchor))
    next_input = append(path, "user", "B")
    receipt = forwarder.receipt(str(path), next_input)
    assert NativeInputCompletions().claude_receipt("session", "b" * 32, receipt) == []
    assert (
        runner.claude_receipt(
            "session",
            "b" * 32,
            {**receipt, "path": str(tmp_path / "other.jsonl"), "boundaries": []},
        )
        == []
    )
    assert candidate["type"] == NATIVE_INPUT_CANDIDATE
    restarted = NativeInputCompletions()
    restarted.expect_claude("session", "d" * 32)
    restarted.claude_receipt("session", "d" * 32, {"path": str(path), "offset": a})
    fresh = restarted.claude_candidate("session", {"path": str(path), "anchor": anchor})
    assert fresh[0]["marker"] != candidate["marker"]
    ended = restarted.claude_receipt("session", "b" * 32, receipt)
    assert ended == [{"type": NATIVE_INPUT_END, "input_stable_id": fresh[0]["marker"]}]


def test_only_an_armed_stop_adds_an_anchor_and_removal_restores_the_envelope(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from omnigent.native.input_completion import ARMED_MARKER, disarm, observe

    path = tmp_path / "transcript.jsonl"
    append(path, "user", "Request")
    append(path, "assistant", "Answer")
    directory = tmp_path / "bridge"
    directory.mkdir()
    payload = {"hook_event_name": "Stop", "transcript_path": str(path)}
    recorded = []
    monkeypatch.setattr(
        hook,
        "record_hook_event",
        lambda _directory, event, *, check_transcript_root=True, tmux_pane=None: recorded.append(
            dict(event)
        ),
    )
    monkeypatch.setattr(hook, "_conversation_url_for_active_session", lambda *args: None)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.lifecycle.record_hook_lifecycle", lambda *args: None
    )
    capture = Mock(wraps=hook._offset_after_last_main_reply)
    monkeypatch.setattr(hook, "_offset_after_last_main_reply", capture)
    hook.record_hook_payload(directory, dict(payload))
    assert recorded[-1] == payload
    capture.assert_not_called()
    marker = directory / ARMED_MARKER
    marker.touch()
    hook.record_hook_payload(directory, dict(payload))
    assert recorded[-1] == {**payload, "omnigent_completion_anchor": path.stat().st_size}
    # A leftover marker cannot re-create a process-local observer after restart.
    disarm("restarted")
    observe("restarted", "claude_boundary", recorded[-1])
    assert (
        NativeInputCompletions().claude_candidate(
            "restarted", {"path": str(path), "anchor": path.stat().st_size}
        )
        == []
    )
    marker.unlink()
    hook.record_hook_payload(directory, dict(payload))
    assert recorded[-1] == payload
    capture.assert_called_once()


@pytest.mark.asyncio
async def test_an_armed_observer_keeps_the_existing_forwarder_wire_payload(tmp_path):
    from unittest.mock import Mock

    import httpx

    from omnigent.harnesses.claude_native import forwarder
    from omnigent.native.input_completion import arm, disarm

    path = tmp_path / "transcript.jsonl"
    offset = append(path, "user", "Request")
    bodies = []

    def accepted(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"queued": False})

    item = bridge.ClaudeTranscriptItem(
        source_id="exact-mirror",
        item_type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Request"}]},
        response_id="turn",
        transcript_path=str(path),
        transcript_offset=offset,
    )
    observer = Mock()
    boundaries = ClaudeInputBoundaries()
    disarm("wire-session")
    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(accepted)
    ) as client:
        await forwarder._post_external_conversation_item(
            client, session_id="wire-session", item=item, input_boundaries=boundaries
        )
        observer.assert_not_called()
        arm("wire-session", observer)
        try:
            await forwarder._post_external_conversation_item(
                client, session_id="wire-session", item=item, input_boundaries=boundaries
            )
            observer.assert_called_once()
            assert observer.call_args.args[0] == "claude_receipt"
        finally:
            disarm("wire-session")
    assert bodies[0] == bodies[1]
    assert "native_input_receipt" not in bodies[1]["data"]


def _user_line(text):
    return json.dumps(
        {
            "type": "user",
            "uuid": text,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        }
    )


@pytest.mark.parametrize("method", ["receipt", "acknowledge"])
@pytest.mark.parametrize("swap", ["symlink", "fifo"])
def test_a_sandboxed_transcript_swapped_after_its_stop_is_not_read_outside_the_root(
    tmp_path, method, swap, monkeypatch
):
    """A transcript swapped for a link or FIFO after its Stop is never read on the host."""
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    root_folder = tmp_path / "projects" / "-workspace"
    root_folder.mkdir(parents=True)
    bridge_dir = bridge.bridge_dir_for_bridge_id("conv_swapped_transcript")
    bridge.set_sandboxed_transcript_root(bridge_dir, root_folder)
    # The pinned root the host reads through, as a sandboxed session's record yields it.
    root = bridge.sandboxed_transcript_root(bridge_dir)
    transcript = root_folder / "session.jsonl"
    transcript.write_text(_user_line("legit") + "\n", encoding="utf-8")
    boundaries = ClaudeInputBoundaries()
    legit = boundaries.candidate(str(transcript), 0, root)
    # Sanity: the legitimate transcript is readable through the root before the swap.
    assert legit["first_main_kind"] == "input"
    transcript.unlink()
    if swap == "symlink":
        outside = tmp_path / "outside.jsonl"
        outside.write_text(_user_line("host-only") + "\n", encoding="utf-8")
        transcript.symlink_to(outside)
    else:
        os.mkfifo(transcript)

    outcome = {}

    def run():
        if method == "receipt":
            outcome["boundaries"] = boundaries.receipt(str(transcript), 0, root)["boundaries"]
        else:
            boundaries.acknowledge(str(transcript), 10**6, root)
            outcome["boundaries"] = boundaries.receipt(str(transcript), 0, root)["boundaries"]

    # A FIFO open blocks on the base code, so the read runs on a thread with a deadline.
    reader = threading.Thread(target=run, daemon=True)
    reader.start()
    reader.join(timeout=5)
    assert not reader.is_alive(), "reading a swapped transcript blocked the forwarder"
    if method == "receipt":
        assert all("first_main_kind" not in entry for entry in outcome["boundaries"])
    else:
        # The host-only user line must not discard the candidate's anchor.
        assert len(outcome["boundaries"]) == 1
