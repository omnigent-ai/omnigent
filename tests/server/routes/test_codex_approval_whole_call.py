"""Tests for the whole shell call on Codex command approvals."""

from __future__ import annotations

from omnigent.policies.shell_approval import SHELL_COMMAND_MAX_CHARS
from omnigent.server.routes._codex_elicitation import (
    _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD,
    CodexElicitationRequest,
    parse_codex_elicitation_request,
)
from omnigent.server.schemas import ElicitationResult

LONG_COMMAND = "echo " + "x" * 2000


def _command_approval(params: dict) -> CodexElicitationRequest:
    return parse_codex_elicitation_request(
        {"id": 7, "method": _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD, "params": params}
    )


def test_a_long_command_carries_its_whole_shell_command_with_kind_and_network_host() -> None:
    request = _command_approval(
        {
            "threadId": "thr_1",
            "turnId": "turn_1",
            "itemId": "call_1",
            "command": LONG_COMMAND,
            "cwd": "/repo",
            "reason": "Install the package",
            "kind": "command",
            "networkApprovalContext": {"host": "pypi.org", "protocol": "https"},
        }
    )

    assert not request.too_long_to_review
    assert request.params.model_dump()["shell_command"] == {
        "command": LONG_COMMAND,
        "command_truncated": False,
        "purpose": "Install the package",
        "cwd": "/repo",
        "other_arguments": {
            "kind": "command",
            "networkApprovalContext": {"host": "pypi.org", "protocol": "https"},
        },
    }


def test_a_command_without_a_kind_or_network_context_is_a_plain_command() -> None:
    shell_command = _command_approval({"command": "ls"}).params.model_dump()["shell_command"]

    assert shell_command["other_arguments"] == {"kind": "command"}


def test_a_stdin_write_keeps_its_kind() -> None:
    shell_command = _command_approval(
        {"command": "python", "kind": "writeStdin"}
    ).params.model_dump()["shell_command"]

    assert shell_command["other_arguments"] == {"kind": "writeStdin"}


def test_a_command_too_long_to_show_is_declined_without_a_card() -> None:
    request = _command_approval({"command": "x" * (SHELL_COMMAND_MAX_CHARS + 1)})

    assert request.too_long_to_review
    assert "shell_command" not in request.params.model_dump()
    assert request.build_response(ElicitationResult(action="decline")) == {"decision": "decline"}


def test_an_approval_without_a_command_is_not_too_long() -> None:
    assert not _command_approval({"threadId": "thr_1"}).too_long_to_review
