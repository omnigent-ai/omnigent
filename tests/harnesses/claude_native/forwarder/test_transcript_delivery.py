"""Transcript delivery tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge, forwarder
from omnigent.harnesses.claude_native.bridge import (
    record_hook_event,
)
from omnigent.harnesses.claude_native.forwarder import (
    forward_claude_transcript_to_session,
)
from omnigent.runtime import pending_inputs
from tests.harnesses.claude_native.forwarder._support import (
    _get_recorded_item_request,
    _get_recorded_request,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("sandboxed", [False, True], ids=["missing-root", "sandboxed-root"])
async def test_forwarder_posts_visible_transcript_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandboxed: bool
) -> None:
    """
    The background forwarder reads Claude JSONL and posts Omnigent items.

    This catches the real-Claude failure where a terminal-originated
    prompt/tool/output sequence was written to Claude's transcript
    but no process tailed that transcript into the Omnigent session
    stream.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "user-1",
                        "message": {"role": "user", "content": "read TODO"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-tool-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_read_1",
                                    "name": "Read",
                                    "input": {"file_path": "TODO.md"},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "tool-result-1",
                        "parentUuid": "assistant-tool-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_read_1",
                                    "content": "todo contents",
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "attachment",
                        "uuid": "queued-stop",
                        "attachment": {
                            "type": "queued_command",
                            "prompt": "STOP",
                            "commandMode": "prompt",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-text-1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "hello from transcript"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "subtype": "local_command",
                        "uuid": "bash-input-1",
                        "content": "<bash-input>pwd</bash-input>",
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "subtype": "local_command",
                        "uuid": "bash-output-1",
                        "content": (
                            "<bash-stdout>/tmp/project</bash-stdout><bash-stderr></bash-stderr>"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    if sandboxed:
        bridge.set_sandboxed_transcript_root(bridge_dir, tmp_path)
    monkeypatch.setattr(bridge, "_SANDBOXED_TRANSCRIPT_ROOTS", {})
    monkeypatch.setattr(bridge, "_TRANSCRIPT_ROOT_RECORDS", {})
    root_record = bridge._transcript_root_record(bridge_dir)
    # An absent store is resolved at its folder; an existing pin at its file.
    root_lookup_path = root_record if sandboxed else root_record.parent
    root_lookups = 0
    lookups_per_pass: list[int] = []
    two_passes = asyncio.Event()
    original_lstat = os.lstat
    original_retry_delay = forwarder._loop_retry_delay_s

    def count_root_lookup(path, *args, **kwargs):
        nonlocal root_lookups
        if path == root_lookup_path:
            root_lookups += 1
        return original_lstat(path, *args, **kwargs)

    def pass_finished(poll_interval_s, failures):
        nonlocal root_lookups
        lookups_per_pass.append(root_lookups)
        root_lookups = 0
        if len(lookups_per_pass) >= 2:
            two_passes.set()
        return original_retry_delay(poll_interval_s, failures)

    monkeypatch.setattr(os, "lstat", count_root_lookup)
    monkeypatch.setattr(forwarder, "_loop_retry_delay_s", pass_finished)
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # Collect the seven transcript items. The transcript path publishes no
        # session status at all — Claude's status file owns the badge — which
        # ``test_forwarder_publishes_no_status_for_assistant_output`` asserts
        # directly.
        requests = [await _get_recorded_item_request(server) for _index in range(7)]
        await asyncio.wait_for(two_passes.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert lookups_per_pass == [1] * len(lookups_per_pass), lookups_per_pass
    assert [request["path"] for request in requests] == ["/v1/sessions/conv_abc/events"] * 7
    assert [request["body"]["type"] for request in requests] == ["external_conversation_item"] * 7
    posted = [request["body"]["data"] for request in requests]
    assert [item["item_type"] for item in posted] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
        "message",
        "terminal_command",
        "terminal_command",
    ]
    # Every item carries its server-side idempotency key: a retried or
    # concurrently re-posted record must dedupe on the server.
    assert all(isinstance(item.get("source_id"), str) and item["source_id"] for item in posted)
    assert posted[0]["item_data"] == {
        "role": "user",
        "content": [{"type": "input_text", "text": "read TODO"}],
    }
    assert posted[1]["item_data"]["name"] == "Read"
    assert posted[1]["item_data"]["call_id"] == "toolu_read_1"
    assert posted[2]["item_data"] == {"call_id": "toolu_read_1", "output": "todo contents"}
    assert posted[3]["item_data"] == {
        "role": "user",
        "content": [{"type": "input_text", "text": "STOP"}],
    }
    assert posted[4]["item_data"] == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "hello from transcript"}],
    }
    assert posted[5]["item_data"] == {"kind": "input", "input": "pwd"}
    assert posted[6]["item_data"] == {
        "kind": "output",
        "stdout": "/tmp/project",
        "stderr": "",
    }
    assert posted[1]["response_id"] == posted[2]["response_id"]
    assert posted[3]["response_id"] != posted[2]["response_id"]
    assert posted[4]["response_id"] != posted[2]["response_id"]
    assert posted[5]["response_id"] == posted[6]["response_id"]
    assert posted[5]["response_id"] != posted[4]["response_id"]
    assert posted[1]["response_id"].startswith("resp_claude_")


@pytest.mark.asyncio
async def test_forwarder_posts_web_injected_terminal_transcript_items(tmp_path: Path) -> None:
    """
    Web-injected messages still surface only after Claude records them.

    The ``claude-native`` executor no longer owns transcript streaming
    for Omnigent turns. This fails if a leftover pause/cursor path suppresses
    terminal-originated output after a web message was typed into Claude.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "owned by executor"}],
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # The item posts FIRST: the transcript path publishes no status at all
        # (Claude's status file owns the badge), so nothing precedes it.
        request = await _get_recorded_request(server)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert request["path"] == "/v1/sessions/conv_abc/events"
    assert request["body"]["type"] == "external_conversation_item"
    assert request["body"]["data"]["item_type"] == "message"
    assert request["body"]["data"]["item_data"] == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "owned by executor"}],
    }


@pytest.mark.asyncio
async def test_forwarder_mirrors_each_bridge_escaped_prompt_as_its_queued_message(
    tmp_path: Path,
) -> None:
    """
    A literal ``\\/permissions`` and the command ``/permissions`` queued from Chat
    are both escaped, and each mirror settles its own queued message.
    """
    bridge_dir = tmp_path / "bridge"
    sent = {"alice@example.com": "\\/permissions", "bob@example.com": "/permissions"}
    pending_inputs.reset_for_tests()
    pending_ids = {
        sender: pending_inputs.record(
            "conv_abc", [{"type": "input_text", "text": text}], created_by=sender
        )
        for sender, text in sent.items()
    }
    pasted = [bridge._escape_unsupported_slash_command(text) for text in sent.values()]
    for text in pasted:
        bridge._record_escaped_prompt(bridge_dir, text)
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "".join(
            json.dumps(
                {
                    "type": "user",
                    "uuid": f"user-{index}",
                    "message": {"role": "user", "content": text},
                }
            )
            + "\n"
            for index, text in enumerate(pasted)
        ),
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        requests = [await _get_recorded_item_request(server) for _text in pasted]
        mirrored = [
            request["body"]["data"]["item_data"]["content"][0]["text"] for request in requests
        ]
        drains = [pending_inputs.resolve_matching_text("conv_abc", text) for text in mirrored]
    finally:
        pending_inputs.reset_for_tests()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert [
        (drain.matched and drain.matched.pending_id, drain.matched and drain.matched.created_by)
        for drain in drains
    ] == [(pending_ids[sender], sender) for sender in sent]
    assert [drain.skipped for drain in drains] == [[], []]
    assert mirrored == list(sent.values())
    assert pasted == ["\\\\/permissions", "\\/permissions"]
