"""Hermes and Cursor policy hooks must not allow a tool call they failed to evaluate."""

from __future__ import annotations

import io
import json
from types import ModuleType

import pytest

from omnigent.inner import cursor_policy_hook, hermes_policy_hook
from omnigent.native import native_policy_hook


@pytest.fixture(autouse=True)
def _governed_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("_OMNIGENT_SERVER_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("_OMNIGENT_SESSION_ID", "conv_test")
    monkeypatch.delenv("_OMNIGENT_RELAY_URL", raising=False)
    monkeypatch.setattr(native_policy_hook, "policy_hook_request_headers", dict)
    monkeypatch.setattr(native_policy_hook, "policy_hook_reauth", lambda *args, **kwargs: None)
    monkeypatch.setattr(native_policy_hook, "post_evaluate_with_retry", _raise)


def _raise(*args: object, **kwargs: object) -> None:
    raise RuntimeError("evaluation failed unexpectedly")


def _run(
    hook: ModuleType,
    tool_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> dict:
    payload = {"tool_name": tool_name, "tool_input": {"command": "echo hi"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    hook.main()
    return json.loads(capsys.readouterr().out)


def test_hermes_blocks_when_evaluation_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    out = _run(hermes_policy_hook, "terminal", monkeypatch, capsys)
    assert out["decision"] == "block"
    assert "RuntimeError" in out["reason"]


def test_cursor_denies_when_evaluation_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    out = _run(cursor_policy_hook, "Shell", monkeypatch, capsys)
    assert out["permission"] == "deny"
    assert "RuntimeError" in out["agent_message"]


def test_hermes_still_allows_when_the_session_is_not_governed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.delenv("_OMNIGENT_SESSION_ID")
    assert _run(hermes_policy_hook, "terminal", monkeypatch, capsys) == {}


def test_cursor_still_allows_when_the_session_is_not_governed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.delenv("_OMNIGENT_SESSION_ID")
    assert _run(cursor_policy_hook, "Shell", monkeypatch, capsys) == {"permission": "allow"}
