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
