"""Trusted sender-context transport for native Codex prompts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
from omnigent.harnesses.codex_native.sender_context import (
    CODEX_SENDER_CONTEXT_DISABLED_FILE,
    CODEX_SENDER_CONTEXT_QUEUE_FILE,
    CODEX_TMUX_TARGET_FILE,
    SenderContextUnavailable,
    add_record,
    configure_protocol,
    disable_sender_context,
    prompt_digest,
    sender_context_public_key,
    take_context,
    terminal_input_is_clean,
    write_tmux_target,
)

_SIGNING_KEY = "runner-secret"
_PUBLIC_KEY = sender_context_public_key(_SIGNING_KEY)


def _take(path: Path, payload: dict[str, object]) -> str | None:
    return take_context(path, payload, public_key=_PUBLIC_KEY)


def _state(path: Path, *, turn_id: str | None) -> CodexNativeBridgeState:
    state = CodexNativeBridgeState(
        session_id="conversation",
        socket_path=str(path / "app-server.sock"),
        thread_id="thread-1",
        codex_home=str(path / "home"),
        active_turn_id=turn_id,
    )
    write_bridge_state(path, state)
    return state


@pytest.mark.parametrize("turn_id", [None, "turn-1"], ids=["start", "steer"])
def test_signed_context_matches_exact_prompt_thread_and_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn_id: str | None
) -> None:
    """Both delivery modes have a proven-valid control before negative cases."""
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id=turn_id)
    items = [
        {"type": "text", "text": "first"},
        {"type": "localImage", "path": "/workspace/image.png"},
        {"type": "text", "text": "second"},
    ]
    add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=turn_id,
        input_items=items,
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )
    hook_turn = turn_id or "turn-started"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": state.thread_id,
        "turn_id": hook_turn,
        "prompt": "firstsecond",
    }

    assert prompt_digest(items) == prompt_digest([{"type": "text", "text": "firstsecond"}])
    assert _take(tmp_path, payload) == "Message sender: Alice"


def test_start_context_does_not_depend_on_forwarder_turn_timing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt hook precedes the forwarder's turn-started bridge update."""
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id=None)
    add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=None,
        input_items=[{"type": "text", "text": "fresh prompt"}],
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )

    assert (
        _take(
            tmp_path,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": state.thread_id,
                "turn_id": "turn-created-inside-start",
                "prompt": "fresh prompt",
            },
        )
        == "Message sender: Alice"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("prompt", "other"), ("session_id", "other-thread"), ("turn_id", "other-turn")],
)
def test_context_fails_closed_on_correlation_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id="turn-1")
    items = [{"type": "text", "text": "same"}]
    add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=state.active_turn_id,
        input_items=items,
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": state.thread_id,
        "turn_id": state.active_turn_id,
        "prompt": "same",
    }
    payload[field] = value

    assert _take(tmp_path, payload) is None


def test_context_omits_forged_record_and_direct_terminal_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = True
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: clean,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id="turn-1")
    record_id = add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=state.active_turn_id,
        input_items=[{"type": "text", "text": "same"}],
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )
    queue_path = tmp_path / CODEX_SENDER_CONTEXT_QUEUE_FILE
    queue = json.loads(queue_path.read_text())
    queue["entries"][0]["sender"] = "Message sender: Mallory"
    queue_path.write_text(json.dumps(queue))
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": state.thread_id,
        "turn_id": state.active_turn_id,
        "prompt": "same",
    }
    assert record_id
    assert _take(tmp_path, payload) is None

    add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=state.active_turn_id,
        input_items=[{"type": "text", "text": "next"}],
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )
    clean = False
    assert _take(tmp_path, {**payload, "prompt": "next"}) is None


def test_context_requires_proven_protocol_and_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    state = _state(tmp_path, turn_id="turn-1")
    kwargs = {
        "thread_id": state.thread_id,
        "turn_id": state.active_turn_id,
        "input_items": [{"type": "text", "text": "same"}],
        "sender": "Message sender: Alice",
        "signing_key": _SIGNING_KEY,
    }
    with pytest.raises(SenderContextUnavailable):
        add_record(tmp_path, **kwargs)

    configure_protocol(tmp_path, supported=True)
    for _ in range(32):
        add_record(tmp_path, **kwargs)
    with pytest.raises(SenderContextUnavailable, match="32 records"):
        add_record(tmp_path, **kwargs)

    configure_protocol(tmp_path, supported=True)
    with pytest.raises(SenderContextUnavailable, match="64 KiB"):
        add_record(tmp_path, **{**kwargs, "sender": "x" * (64 * 1024)})


def test_ambiguous_matching_records_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id=None)
    for sender in ("Message sender: Alice", ""):
        add_record(
            tmp_path,
            thread_id=state.thread_id,
            turn_id=None,
            input_items=[{"type": "text", "text": "same"}],
            sender=sender,
            signing_key=_SIGNING_KEY,
        )

    assert (
        _take(
            tmp_path,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": state.thread_id,
                "turn_id": "turn-new",
                "prompt": "same",
            },
        )
        is None
    )
    assert not (tmp_path / CODEX_SENDER_CONTEXT_QUEUE_FILE).exists()


def test_protocol_relaunch_clears_stale_queue_and_tmux_target(tmp_path: Path) -> None:
    (tmp_path / CODEX_SENDER_CONTEXT_QUEUE_FILE).write_text('{"entries": []}')
    (tmp_path / CODEX_TMUX_TARGET_FILE).write_text(
        '{"socket_path": "/stale/socket", "tmux_target": "old"}'
    )

    configure_protocol(tmp_path, supported=True)

    assert not (tmp_path / CODEX_SENDER_CONTEXT_QUEUE_FILE).exists()
    assert not (tmp_path / CODEX_TMUX_TARGET_FILE).exists()


def test_hook_lock_failure_omits_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id="turn-1")
    add_record(
        tmp_path,
        thread_id=state.thread_id,
        turn_id=state.active_turn_id,
        input_items=[{"type": "text", "text": "same"}],
        sender="Message sender: Alice",
        signing_key=_SIGNING_KEY,
    )

    def lock_fails(_path: Path):
        raise SenderContextUnavailable("lock failed")

    monkeypatch.setattr("omnigent.harnesses.codex_native.sender_context._queue_lock", lock_fails)
    assert (
        _take(
            tmp_path,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": state.thread_id,
                "turn_id": state.active_turn_id,
                "prompt": "same",
            },
        )
        is None
    )


def test_signed_tmux_target_rejects_mutable_coordinate_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_tmux_target(
        tmp_path,
        tmp_path / "tmux.sock",
        "codex:0.0",
        signing_key=_SIGNING_KEY,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout="0\n"),
    )
    assert terminal_input_is_clean(tmp_path, _PUBLIC_KEY)

    target_path = tmp_path / CODEX_TMUX_TARGET_FILE
    target = json.loads(target_path.read_text())
    target["socket_path"] = "/attacker/clean.sock"
    target_path.write_text(json.dumps(target))

    assert not terminal_input_is_clean(tmp_path, _PUBLIC_KEY)


def test_failed_sentinel_poison_blocks_stale_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.sender_context.terminal_input_is_clean",
        lambda _path, _public_key: True,
    )
    configure_protocol(tmp_path, supported=True)
    state = _state(tmp_path, turn_id="turn-1")
    kwargs = {
        "thread_id": state.thread_id,
        "turn_id": state.active_turn_id,
        "input_items": [{"type": "text", "text": "same"}],
        "signing_key": _SIGNING_KEY,
    }
    add_record(tmp_path, **kwargs, sender="Message sender: Alice")
    disable_sender_context(tmp_path)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": state.thread_id,
        "turn_id": state.active_turn_id,
        "prompt": "same",
    }

    assert (tmp_path / CODEX_SENDER_CONTEXT_DISABLED_FILE).exists()
    assert _take(tmp_path, payload) is None

    add_record(tmp_path, **kwargs, sender="")
    assert not (tmp_path / CODEX_SENDER_CONTEXT_DISABLED_FILE).exists()
    assert _take(tmp_path, payload) == ""
    assert not (tmp_path / CODEX_SENDER_CONTEXT_QUEUE_FILE).exists()
