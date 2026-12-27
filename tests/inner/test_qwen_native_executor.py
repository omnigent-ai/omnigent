"""Unit tests for QwenNativeExecutor — the harness-side input-file injector.

Mirrors ``tests/inner/test_goose_native_executor.py`` (the closest analog), plus
qwen-specific coverage for the boot-order readiness gate (``_ensure_ready``) that
goose/cursor don't have — qwen drops a submit appended before its input watcher
starts, so the executor must wait for qwen to be ready before the first append.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.harnesses.qwen_native.bridge import input_file_path
from omnigent.inner import qwen_native_executor as qne
from omnigent.inner.executor import ExecutorError, TurnComplete


def test_supports_flags(tmp_path: Path) -> None:
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    # Output is shown by the embedded terminal + mirrored by the forwarder, and
    # mid-turn steering is appended as another submit line.
    assert ex.supports_streaming() is False
    assert ex.supports_live_message_queue() is True


def test_content_to_text_plain_and_parts(tmp_path: Path) -> None:
    assert qne._content_to_text("hello", tmp_path) == "hello"
    blocks = [{"type": "input_text", "text": "a"}, {"type": "text", "text": "b"}]
    assert qne._content_to_text(blocks, tmp_path) == "a\n\nb"
    # Unknown / empty shapes degrade to empty rather than raising.
    assert qne._content_to_text(None, tmp_path) == ""
    assert qne._content_to_text([{"type": "image"}], tmp_path) == ""


def test_content_to_text_materializes_attachment(tmp_path: Path) -> None:
    # An image/file block carrying a base64 data URI is written to the bridge
    # dir and referenced by path (so qwen can open it), not inlined as base64.
    png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    out = qne._content_to_text(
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
    assert qne._latest_user_text(messages, tmp_path) == "second"
    assert qne._latest_user_text([{"role": "assistant", "content": "x"}], tmp_path) == ""


def test_bridge_dir_from_env_requires_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(qne.BRIDGE_DIR_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError):
        qne._bridge_dir_from_env()


def test_bridge_dir_from_env_reads_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(qne.BRIDGE_DIR_ENV_VAR, str(tmp_path))
    assert qne._bridge_dir_from_env() == tmp_path


async def test_run_turn_injects_latest_user_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: order.append("ready") or True)

    def _record_submit(_bridge_dir: Path, *, content: str) -> None:
        order.append(f"submit:{content}")

    monkeypatch.setattr(qne, "submit_user_message", _record_submit)
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "user", "content": "do it"}], [], "")]
    # Readiness is awaited BEFORE the submit (else qwen drops the first message).
    assert order == ["ready", "submit:do it"]
    assert len(events) == 1 and isinstance(events[0], TurnComplete)
    assert events[0].response is None  # output is terminal-originated


async def test_run_turn_errors_with_no_user_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted: list[str] = []
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: True)
    monkeypatch.setattr(qne, "submit_user_message", lambda *a, **k: submitted.append("x"))
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "assistant", "content": "x"}], [], "")]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert submitted == []  # nothing injected when there's no user text


async def test_run_turn_surfaces_bridge_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: True)

    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("input file gone")

    monkeypatch.setattr(qne, "submit_user_message", _boom)
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "user", "content": "hi"}], [], "")]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)


async def test_enqueue_session_message_injects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: True)
    monkeypatch.setattr(
        qne, "submit_user_message", lambda bridge_dir, *, content: seen.append(content)
    )
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    assert await ex.enqueue_session_message("main", "steer") is True
    assert seen == ["steer"]
    # Empty content is a no-op (no injection).
    assert await ex.enqueue_session_message("main", "") is False
    assert seen == ["steer"]


async def test_ensure_ready_does_not_latch_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready_calls = {"n": 0}

    def _timeout(*_a: object, **_k: object) -> bool:
        ready_calls["n"] += 1
        return False  # readiness gate times out every time

    submitted: list[str] = []
    monkeypatch.setattr(qne, "wait_for_ready", _timeout)
    monkeypatch.setattr(
        qne, "submit_user_message", lambda _b, *, content: submitted.append(content)
    )
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    first = [e async for e in ex.run_turn([{"role": "user", "content": "a"}], [], "")]
    second = [e async for e in ex.run_turn([{"role": "user", "content": "b"}], [], "")]
    # On timeout the gate is NOT latched — it re-checks each turn (qwen is almost
    # certainly up by the next one) — and each timed-out turn fails instead of
    # submitting a line qwen's input watcher would skip.
    assert ready_calls["n"] == 2
    assert [type(e) for e in first + second] == [ExecutorError, ExecutorError]
    assert submitted == []
    assert ex._ready is False


async def test_run_turn_readiness_timeout_fails_without_submitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[object] = []
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: waits.append(k["timeout_s"]))
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "user", "content": "hello"}], [], "")]
    # Exactly one ExecutorError, no TurnComplete, and no submit line on disk: the
    # turn failed loudly instead of the message being silently dropped.
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "the message was not sent" in events[0].message
    # Nothing reached qwen, so the server keeps the message for a resend, and qwen,
    # still booting, keeps running.
    assert events[0].undelivered is True
    assert events[0].preserve_session is True
    assert events[0].code == "qwen_input_not_ready"
    # The wait and the error text use the same bound.
    assert waits == [qne.READY_TIMEOUT_S]
    assert f"within {qne.READY_TIMEOUT_S:.0f}s" in events[0].message
    assert not input_file_path(tmp_path).exists()
    assert ex._ready is False


async def test_enqueue_session_message_readiness_timeout_appends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: False)
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    assert await ex.enqueue_session_message("main", "steer") is False
    assert not input_file_path(tmp_path).exists()


async def test_run_turn_write_failure_is_not_reported_undelivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed append may have written the line, so it must not be offered for a resend."""
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: True)

    def _write_fails(*_a: object, **_k: object) -> None:
        raise RuntimeError("input file write failed")

    monkeypatch.setattr(qne, "submit_user_message", _write_fails)
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "user", "content": "hello"}], [], "")]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].undelivered is False


async def test_run_turn_submits_after_earlier_readiness_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = iter([False, True])
    monkeypatch.setattr(qne, "wait_for_ready", lambda *a, **k: next(ready))
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    first = [e async for e in ex.run_turn([{"role": "user", "content": "a"}], [], "")]
    assert len(first) == 1
    assert isinstance(first[0], ExecutorError)
    second = [e async for e in ex.run_turn([{"role": "user", "content": "b"}], [], "")]
    # The next turn re-checks readiness and, once qwen is up, submits normally.
    assert len(second) == 1
    assert isinstance(second[0], TurnComplete)
    lines = [
        json.loads(line)
        for line in input_file_path(tmp_path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines == [{"type": "submit", "text": "b"}]
    assert ex._ready is True


async def test_ensure_ready_is_latched_across_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready_calls = {"n": 0}

    def _wait(*_a: object, **_k: object) -> bool:
        ready_calls["n"] += 1
        return True

    monkeypatch.setattr(qne, "wait_for_ready", _wait)
    monkeypatch.setattr(qne, "submit_user_message", lambda *a, **k: None)
    ex = qne.QwenNativeExecutor(bridge_dir=tmp_path)
    async for _ in ex.run_turn([{"role": "user", "content": "one"}], [], ""):
        pass
    await ex.enqueue_session_message("main", "two")
    async for _ in ex.run_turn([{"role": "user", "content": "three"}], [], ""):
        pass
    # Readiness is awaited once per session, not once per turn (warm turns don't
    # re-block on the events-file poll).
    assert ready_calls["n"] == 1
