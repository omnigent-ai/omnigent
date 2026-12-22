"""Tests for the whole call on Codex command approvals."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.routes._codex_elicitation import (
    _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD,
    parse_codex_elicitation_request,
)

# Longer than any card preview or former cap, so only an uncut command matches.
LONG_COMMAND = "echo " + "x" * 20_000
NETWORK_CONTEXT = {"host": "pypi.org", "protocol": "https"}
ADDITIONAL_PERMISSIONS = {"fileSystem": {"write": ["/repo/build"]}, "network": {"enabled": True}}


def _tool_input(params: dict[str, Any]) -> dict[str, Any]:
    request = parse_codex_elicitation_request(
        {"id": 7, "method": _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD, "params": params}
    )
    return request.params.model_dump()["tool_input"]


def test_a_long_command_carries_its_whole_call_with_its_grants() -> None:
    tool_input = _tool_input(
        {
            "threadId": "thr_1",
            "turnId": "turn_1",
            "itemId": "call_1",
            "command": LONG_COMMAND,
            "cwd": "/repo",
            "reason": "Install the package",
            "kind": "command",
            "networkApprovalContext": NETWORK_CONTEXT,
            "additionalPermissions": ADDITIONAL_PERMISSIONS,
            "environmentId": "env_1",
        }
    )

    assert tool_input == {
        "command": LONG_COMMAND,
        "kind": "command",
        "networkApprovalContext": NETWORK_CONTEXT,
        "additionalPermissions": ADDITIONAL_PERMISSIONS,
        "environmentId": "env_1",
        "description": "Install the package",
    }


@pytest.mark.parametrize(
    ("params", "tool_input"),
    [
        ({"command": "ls"}, {"command": "ls", "kind": "command"}),
        (
            {"command": "ls", "networkApprovalContext": None, "additionalPermissions": None},
            {"command": "ls", "kind": "command"},
        ),
        ({"command": "python", "kind": "writeStdin"}, {"command": "python", "kind": "writeStdin"}),
    ],
    ids=["no_context", "null_context", "stdin_write"],
)
def test_the_call_names_its_kind_and_only_the_grants_present(
    params: dict[str, Any], tool_input: dict[str, Any]
) -> None:
    assert _tool_input(params) == tool_input
