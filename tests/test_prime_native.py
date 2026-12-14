"""Unit tests for the prime-native harness (omni prime / omni prime-agent)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.harnesses.prime_native import bridge, forwarder
from omnigent.inner.executor import Message, TurnComplete
from omnigent.inner.prime_native_executor import PrimeNativeExecutor


def test_prime_aliases_and_native_classification() -> None:
    assert canonicalize_harness("prime") == "prime-native"
    assert canonicalize_harness("prime-agent") == "prime-native"
    assert canonicalize_harness("native-prime") == "prime-native"
    assert is_native_harness("prime")
    assert is_native_harness("prime-agent")
    assert is_native_harness("prime-native")


def test_cli_registers_prime_and_prime_agent() -> None:
    runner = CliRunner()
    res_prime = runner.invoke(cli, ["prime", "--help"])
    assert res_prime.exit_code == 0, res_prime.output
    assert "Launch Prime Agent with Omnigent" in res_prime.output

    res_alias = runner.invoke(cli, ["prime-agent", "--help"])
    assert res_alias.exit_code == 0, res_alias.output
    assert "Alias for" in res_alias.output


def test_discover_prime_session_and_claim_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(bridge, "_query_prime_daemon_sessions", list)

    sessions_dir = tmp_path / "prime-sessions"
    sessions_dir.mkdir()
    monkeypatch.setenv("PRIME_AGENT_SESSIONS_DIR", str(sessions_dir))

    workspace = tmp_path / "repo"
    workspace.mkdir()
    now_iso = "2026-12-07T10:15:00.000Z"
    sfile = sessions_dir / "sess-1.jsonl"
    sfile.write_text(
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": "sess-1",
                "timestamp": now_iso,
                "cwd": str(workspace),
                "rlmDepth": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    bridge_a = bridge.bridge_dir_for_session_id("conv_a")
    bridge_b = bridge.bridge_dir_for_session_id("conv_b")

    found_a = bridge.discover_prime_session(
        workspace=str(workspace),
        launch_epoch_s=0.0,
        bridge_dir=bridge_a,
        owner_id="conv_a",
    )
    assert found_a is not None
    assert found_a["prime_session_id"] == "sess-1"
    assert found_a["session_file"] == str(sfile)

    # Second session in same workspace must not steal the claimed prime session.
    found_b = bridge.discover_prime_session(
        workspace=str(workspace),
        launch_epoch_s=0.0,
        bridge_dir=bridge_b,
        owner_id="conv_b",
    )
    assert found_b is None


def test_forwarder_parses_prime_jsonl_entries() -> None:
    state = forwarder._ForwardState()

    # 1. model_change
    items, usage, model, status = forwarder._parse_jsonl_entry(
        {"type": "model_change", "id": "m1", "provider": "litellm", "modelId": "gemini-4-neon"},
        agent_name="prime-native-ui",
        state=state,
    )
    assert items == []
    assert usage is None
    assert model == "litellm/gemini-4-neon"
    assert status is None

    # 2. user message
    items, usage, model, status = forwarder._parse_jsonl_entry(
        {
            "type": "message",
            "id": "u1",
            "message": {"role": "user", "content": [{"type": "text", "text": "hello prime"}]},
        },
        agent_name="prime-native-ui",
        state=state,
    )
    assert len(items) == 1
    assert items[0].item_type == "message"
    assert items[0].item_data["role"] == "user"
    assert items[0].item_data["content"][0]["text"] == "hello prime"
    assert status == ("running", "prime_turn_u1")

    # 3. assistant with thinking + toolCall + usage
    items, usage, model, status = forwarder._parse_jsonl_entry(
        {
            "type": "message",
            "id": "a1",
            "message": {
                "role": "assistant",
                "provider": "litellm",
                "model": "gemini-4-neon",
                "stopReason": "toolUse",
                "content": [
                    {"type": "thinking", "thinking": "Let me check."},
                    {
                        "type": "toolCall",
                        "id": "call_1",
                        "name": "python_repl",
                        "arguments": {"code": "1+1"},
                    },
                ],
                "usage": {
                    "input": 1000,
                    "output": 50,
                    "cacheRead": 200,
                    "cacheWrite": 0,
                    "cost": {"total": 0.0125},
                },
            },
        },
        agent_name="prime-native-ui",
        state=state,
    )
    assert [it.item_type for it in items] == ["external_output_reasoning_delta", "function_call"]
    assert items[1].item_data["name"] == "python_repl"
    assert items[1].item_data["call_id"] == "call_1"
    assert usage is not None
    assert usage["cumulative_input_tokens"] == 1200
    assert usage["cumulative_output_tokens"] == 50
    assert usage["cumulative_cost_usd"] == 0.0125
    assert usage["context_tokens"] == 1200
    assert status is None  # still running because toolCall was emitted

    # 4. toolResult
    items, usage, model, status = forwarder._parse_jsonl_entry(
        {
            "type": "message",
            "id": "t1",
            "message": {
                "role": "toolResult",
                "toolCallId": "call_1",
                "toolName": "python_repl",
                "content": [{"type": "text", "text": "2"}],
            },
        },
        agent_name="prime-native-ui",
        state=state,
    )
    assert len(items) == 1
    assert items[0].item_type == "function_call_output"
    assert items[0].item_data == {"call_id": "call_1", "output": "2"}

    # 5. final assistant text -> idle
    items, usage, model, status = forwarder._parse_jsonl_entry(
        {
            "type": "message",
            "id": "a2",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "The answer is 2."}],
            },
        },
        agent_name="prime-native-ui",
        state=state,
    )
    assert len(items) == 1
    assert items[0].item_type == "message"
    assert items[0].item_data["role"] == "assistant"
    assert status == ("idle", "prime_turn_u1")


@pytest.mark.asyncio
async def test_prime_native_executor_injects_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, str, bool]] = []

    def fake_inject(bdir: Path, text: str, *, steer: bool = False) -> None:
        calls.append((bdir, text, steer))

    monkeypatch.setattr("omnigent.inner.prime_native_executor.inject_user_message", fake_inject)
    ex = PrimeNativeExecutor(bridge_dir=tmp_path)
    events = [ev async for ev in ex.run_turn([Message(role="user", content="hi")], [], "")]
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete)
    assert calls == [(tmp_path, "hi", False)]

    ok = await ex.enqueue_session_message("k", "steer me")
    assert ok is True
    assert calls[-1] == (tmp_path, "steer me", True)

def test_list_prime_sessions_categorizes_filters_and_paginates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.prime_native import sessions as prime_sessions

    prime_sessions.clear_prime_sessions_cache()
    sample_rows = [
        {
            "sessionId": "s-running",
            "activeSessionId": "act-run",
            "lifecycle": "live",
            "activity": "working",
            "workerState": "ready",
            "workerPid": 1001,
            "cwd": "/repo/alpha",
            "firstMessage": "Fix the compiler bug",
            "messageCount": 12,
            "modified": "2026-12-07T12:00:00Z",
            "model": {"id": "claude-opus-4-6"},
            "rlmDepth": 0,
        },
        {
            "sessionId": "s-idle",
            "activeSessionId": "act-idle",
            "lifecycle": "live",
            "activity": "idle",
            "workerState": "ready",
            "workerPid": 1002,
            "cwd": "/repo/beta",
            "sessionName": "Release prep",
            "firstMessage": "Cut release",
            "messageCount": 5,
            "modified": "2026-12-07T11:00:00Z",
            "rlmDepth": 0,
        },
        {
            "sessionId": "s-inactive-1",
            "activeSessionId": "s-inactive-1",
            "lifecycle": "live",
            "activity": "idle",
            "cwd": "/repo/alpha",
            "firstMessage": "Older compiler note",
            "messageCount": 3,
            "modified": "2026-12-06T10:00:00Z",
            "rlmDepth": 0,
        },
        {
            "sessionId": "s-inactive-2",
            "lifecycle": "archived",
            "activity": "idle",
            "cwd": "/repo/gamma",
            "firstMessage": "Archived session",
            "messageCount": 2,
            "modified": "2026-12-05T10:00:00Z",
            "rlmDepth": 0,
        },
        {
            "sessionId": "s-draft",
            "lifecycle": "draft",
            "activity": "idle",
            "cwd": "/repo/alpha",
            "firstMessage": "(no messages)",
            "rlmDepth": 0,
        },
        {
            "sessionId": "s-subagent",
            "lifecycle": "live",
            "activity": "idle",
            "workerState": "ready",
            "cwd": "/repo/alpha",
            "firstMessage": "Subagent task",
            "rlmDepth": 1,
        },
    ]

    monkeypatch.setattr(
        prime_sessions, "_fetch_all_prime_sessions", lambda *, refresh=False: sample_rows
    )

    all_res = prime_sessions.list_prime_sessions(limit=2, offset=0)
    assert all_res["counts"] == {"running": 1, "idle": 1, "inactive": 2, "total": 4}
    assert all_res["total_filtered"] == 4
    assert all_res["has_more"] is True
    assert [s["session_id"] for s in all_res["sessions"]] == ["s-running", "s-idle"]
    assert all_res["sessions"][0]["is_live"] is True
    assert all_res["sessions"][0]["active_session_id"] == "act-run"
    assert all_res["sessions"][0]["model"] == "claude-opus-4-6"

    page2 = prime_sessions.list_prime_sessions(limit=2, offset=2)
    assert page2["has_more"] is False
    assert [s["session_id"] for s in page2["sessions"]] == ["s-inactive-1", "s-inactive-2"]
    assert page2["sessions"][0]["active_session_id"] is None

    q_res = prime_sessions.list_prime_sessions(query="compiler")
    assert q_res["total_filtered"] == 2
    assert [s["session_id"] for s in q_res["sessions"]] == ["s-running", "s-inactive-1"]

    inactive_res = prime_sessions.list_prime_sessions(status="inactive")
    assert [s["session_id"] for s in inactive_res["sessions"]] == ["s-inactive-1", "s-inactive-2"]


def test_host_prime_sessions_frame_round_trip() -> None:
    from omnigent.host.frames import (
        HostPrimeSessionsFrame,
        HostPrimeSessionsResultFrame,
        decode_host_frame,
        encode_host_frame,
    )

    req = HostPrimeSessionsFrame(
        request_id="req_1", status="idle", query="polez", limit=25, offset=50, refresh=True
    )
    assert decode_host_frame(encode_host_frame(req)) == req

    res = HostPrimeSessionsResultFrame(
        request_id="req_1",
        status="ok",
        counts={"running": 1, "idle": 36, "inactive": 524, "total": 561},
        sessions=[{"session_id": "s1", "status": "idle"}],
        total_filtered=36,
        has_more=True,
    )
    assert decode_host_frame(encode_host_frame(res)) == res



def test_forwarder_unwraps_daemon_client_inbox_notice_and_keeps_turn_id() -> None:
    from omnigent.harnesses.prime_native.forwarder import _ForwardState, _parse_jsonl_entry

    state = _ForwardState()
    inbox_entry = {
        "type": "custom_message",
        "id": "u1",
        "customType": "inbox_notice",
        "content": (
            "[inbox 22:10 UTC] 1 new message (agent-message); shown below and marked read; "
            "total waiting: 0.\n\n"
            "[agent-message from daemon-client 554f3ffc-141e-4c3c-b455-42b1b6dff13d]\n\n"
            "Can omnigent do fine-grained permissions?"
        ),
    }
    items, _, _, status_edge = _parse_jsonl_entry(
        inbox_entry, agent_name="prime-native-ui", state=state
    )
    assert len(items) == 1
    assert items[0].item_type == "message"
    assert items[0].item_data["role"] == "user"
    assert items[0].item_data["content"][0]["text"] == "Can omnigent do fine-grained permissions?"
    assert status_edge == ("running", "prime_turn_u1")
    assert state.active_turn_response_id == "prime_turn_u1"

    # Follow-up tool call + tool result inherit the same turn response_id
    tool_entry = {
        "type": "message",
        "id": "a1",
        "message": {
            "role": "assistant",
            "stopReason": "toolUse",
            "content": [{"type": "toolCall", "id": "tc1", "name": "python_repl", "arguments": {}}],
        },
    }
    t_items, _, _, t_status = _parse_jsonl_entry(
        tool_entry, agent_name="prime-native-ui", state=state
    )
    assert t_items[0].response_id == "prime_turn_u1"
    assert t_status is None

    # Autonomous assistant turn (without preceding user entry) allocates a turn id + running edge
    state2 = _ForwardState()
    t2_items, _, _, t2_status = _parse_jsonl_entry(
        tool_entry, agent_name="prime-native-ui", state=state2
    )
    assert t2_items[0].response_id == "prime_turn_a1"
    assert t2_status == ("running", "prime_turn_a1")
    assert state2.active_turn_response_id == "prime_turn_a1"
