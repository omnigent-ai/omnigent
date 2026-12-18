"""Unit tests for CopilotNativeExecutor — the harness-side tmux-paste injector.

Mirrors ``tests/inner/test_qwen_native_executor.py``: the executor is a thin
turn/inject shim over :mod:`omnigent.harnesses.copilot_native.bridge` (the
embedded terminal renders output; the forwarder mirrors ``events.jsonl``), plus
coverage for the boot-order readiness gate — copilot drops a paste sent while
the composer is still booting (or the folder-trust dialog is up).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.inner import copilot_native_executor as cne
from omnigent.inner.executor import ExecutorError, TurnComplete


def test_supports_flags(tmp_path: Path) -> None:
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    # Output is shown by the embedded terminal + mirrored by the forwarder, and
    # mid-turn steering is injected as another paste.
    assert ex.supports_streaming() is False
    assert ex.supports_live_message_queue() is True


def test_content_to_text_plain_and_parts(tmp_path: Path) -> None:
    assert cne._content_to_text("hello", tmp_path) == "hello"
    blocks = [{"type": "input_text", "text": "a"}, {"type": "text", "text": "b"}]
    assert cne._content_to_text(blocks, tmp_path) == "a\n\nb"
    # Unknown / empty shapes degrade to empty rather than raising.
    assert cne._content_to_text(None, tmp_path) == ""
    assert cne._content_to_text([{"type": "image"}], tmp_path) == ""


def test_content_to_text_materializes_attachment(tmp_path: Path) -> None:
    # An image/file block carrying a base64 data URI is written to the bridge
    # dir and referenced by path (so copilot can open it), not inlined as base64.
    png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    out = cne._content_to_text(
        [{"type": "input_image", "image_url": png}, {"type": "text", "text": "look"}],
        tmp_path,
    )
    assert "[Attached: " in out
    assert out.endswith("look")  # attachment lines precede the text


def test_latest_user_text_picks_last_user(tmp_path: Path) -> None:
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]
    assert cne._latest_user_text(messages, tmp_path) == "second"
    assert cne._latest_user_text([{"role": "assistant", "content": "x"}], tmp_path) == ""


async def test_run_turn_injects_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(cne, "wait_for_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(
        cne,
        "inject_user_message",
        lambda bridge_dir, *, content: sent.append(content),
    )
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    events = [
        ev
        async for ev in ex.run_turn([{"role": "user", "content": "hello copilot"}], [], "", None)
    ]
    assert sent == ["hello copilot"]
    assert len(events) == 1 and isinstance(events[0], TurnComplete)
    assert ex._ready is True


async def test_run_turn_empty_message_errors(tmp_path: Path) -> None:
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    events = [
        ev async for ev in ex.run_turn([{"role": "assistant", "content": "x"}], [], "", None)
    ]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)


async def test_run_turn_inject_failure_surfaces_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cne, "wait_for_ready", lambda *_a, **_k: True)

    def _boom(bridge_dir: Path, *, content: str) -> None:
        raise RuntimeError("tmux gone")

    monkeypatch.setattr(cne, "inject_user_message", _boom)
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    events = [ev async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "", None)]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)


async def test_ready_timeout_still_injects_and_rechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A readiness timeout must not latch _ready: the next turn re-checks
    # (by then the composer is almost certainly up).
    calls = {"ready": 0, "inject": 0}
    monkeypatch.setattr(
        cne,
        "wait_for_ready",
        lambda *_a, **_k: calls.__setitem__("ready", calls["ready"] + 1) or False,
    )
    monkeypatch.setattr(
        cne,
        "inject_user_message",
        lambda *_a, **_k: calls.__setitem__("inject", calls["inject"] + 1),
    )
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    for _ in range(2):
        [ev async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "", None)]
    assert calls == {"ready": 2, "inject": 2}
    assert ex._ready is False


async def test_enqueue_session_message_injects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(cne, "wait_for_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(
        cne,
        "inject_user_message",
        lambda bridge_dir, *, content: sent.append(content),
    )
    ex = cne.CopilotNativeExecutor(bridge_dir=tmp_path)
    assert await ex.enqueue_session_message("main", "steer") is True
    assert sent == ["steer"]
    assert await ex.enqueue_session_message("main", "") is False
    assert sent == ["steer"]


def test_bridge_dir_from_env_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cne.BRIDGE_DIR_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError, match="required for the copilot-native harness"):
        cne._bridge_dir_from_env()
