"""Tests for native Antigravity bridge interruption through RPC."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.antigravity_native.bridge import (
    AntigravityNativeBridgeState,
    interrupt_turn_via_tui,
    write_bridge_state,
    write_tmux_target,
)
from tests.harnesses.antigravity_native.test_antigravity_native_bridge import (
    _AGY_IDLE_COMPOSER_PANE,
    _AGY_RUNNING_PANE,
    _AGY_SOCKET,
    _AGY_TOOL_APPROVAL_PANE,
    _AGY_TRUST_MENU_PANE,
    _PASTE_COMPOSERS,
    _FakeAgyPane,
    _paste_pane,
)
from tests.harnesses.antigravity_native.test_antigravity_native_bridge import (
    agy_pane as agy_pane,
)

# ---------------------------------------------------------------------------
# Turn interruption through the RPC bridge
# ---------------------------------------------------------------------------

_SEP = "─" * 60
# Layouts agy draws for a running turn, each with its input box on screen.
_AGY_RUNNING_LAYOUTS = {
    "running-stops": _AGY_RUNNING_PANE,
    "running-with-a-draft": f"{_SEP}\n> fix the tests\n{_SEP}\nesc to cancel",
    "background-task-widget": _paste_pane("> ", background_widget=True, footer="esc to cancel"),
    "activity-row-under-composer": (
        f"> fix the tests\n{_SEP}\n>\n{_SEP}\n⣽ Running command... 3s\nesc to cancel"
    ),
    "sub-agent-row-under-composer": f"{_SEP}\n>\n{_SEP}\n  ⎿  Sending to agent...\nesc to cancel",
    "queued-follow-up-row": (
        f"{_SEP}\n>\n{_SEP}\n▸ also run lint (alt+m to send immediately)\n"
        "Press up to edit queued messages"
    ),
    "wrapped-draft": _paste_pane(
        _PASTE_COMPOSERS["wrapped-tail"], background_widget=False, footer="esc to cancel"
    ),
    "multi-line-draft": f"{_SEP}\n> first fix the tests\n  then run lint\n{_SEP}\nesc to cancel",
    "unboxed-prompt": "> \nesc to cancel",
    "two-row-status-line": (
        f"{_SEP}\n>\n{_SEP}\nesc to cancel\n  ~/repo (main)\n  gemini-3 · 12% context"
    ),
}
# Menus drawn over or instead of agy's input box, which would take Escape as their answer.
_AGY_MENU_LAYOUTS = {
    "approval-menu": _AGY_TOOL_APPROVAL_PANE,
    "approval-over-footer": f"{_AGY_TOOL_APPROVAL_PANE}esc to cancel",
    "boxed-approval-over-footer": f"{_SEP}\n{_AGY_TOOL_APPROVAL_PANE}{_SEP}\nesc to cancel",
    "boxed-approval-without-numbers": (
        f"Accept this file edit?\n{_SEP}\n> Yes, accept this change\n"
        f"  No, reject this change\n{_SEP}\nesc to cancel"
    ),
    "approval-under-an-older-prompt-box": (
        f"{_AGY_RUNNING_PANE[: -len('esc to cancel')]}{_AGY_TOOL_APPROVAL_PANE}esc to cancel"
    ),
    "menu-key-hints": (
        f"{_SEP}\n> Allow\n  Deny\n{_SEP}\n↑/↓ Navigate · enter Confirm\nesc to cancel"
    ),
    "unboxed-approval-cursor": "Run this command?\n> Yes, run command\nesc to cancel",
}


def _interrupt_rpc_transport(monkeypatch: pytest.MonkeyPatch, bridge_dir: Path) -> list[str]:
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    cascade_id = "cb69e312-5b01-48e8-91eb-a6d88de48cdf"
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="session-test", conversation_id=cascade_id),
    )
    methods: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "CancelCascadeInvocation":
            return httpx.Response(200, json={})
        assert method == "GetAllCascadeTrajectories"
        status = "IDLE" if "CancelCascadeInvocation" in methods else "RUNNING"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    cascade_id: {
                        "status": f"CASCADE_RUN_STATUS_{status}",
                        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
                        "lastUserInputTime": "2026-06-01T12:00:00Z",
                    }
                }
            },
        )

    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_args, **_kw: 52548)
    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    return methods


@pytest.mark.parametrize(
    "screen",
    [*_AGY_RUNNING_LAYOUTS.values(), _AGY_IDLE_COMPOSER_PANE, *_AGY_MENU_LAYOUTS.values()],
    ids=[*_AGY_RUNNING_LAYOUTS, "idle-screen", *_AGY_MENU_LAYOUTS],
)
def test_interrupt_turn_via_rpc_ignores_terminal_layout(
    tmp_path: Path, agy_pane: _FakeAgyPane, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    """RPC state, not a footer or menu, determines whether the turn stopped."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = screen
    methods = _interrupt_rpc_transport(monkeypatch, bridge_dir)

    assert interrupt_turn_via_tui(bridge_dir, timeout_s=1.0) is True
    assert methods.count("CancelCascadeInvocation") == 1
    assert "HandleCascadeUserInteraction" not in methods
    assert agy_pane.typed == []


def test_interrupt_turn_via_rpc_never_answers_the_trust_menu(
    tmp_path: Path, agy_pane: _FakeAgyPane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping through RPC never answers an unrelated terminal prompt."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_AGY_SOCKET), tmux_target="main")
    agy_pane.screen = _AGY_TRUST_MENU_PANE
    methods = _interrupt_rpc_transport(monkeypatch, bridge_dir)

    assert interrupt_turn_via_tui(bridge_dir, timeout_s=1.0) is True
    assert "HandleCascadeUserInteraction" not in methods
    assert agy_pane.typed == []


def test_interrupt_turn_via_rpc_missing_bridge_is_not_confirmed(tmp_path: Path) -> None:
    """A missing bridge cannot establish that the turn stopped."""
    assert interrupt_turn_via_tui(tmp_path / "bridge") is False
