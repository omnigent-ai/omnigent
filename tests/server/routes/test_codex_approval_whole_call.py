"""Tests for the whole shell call on Codex command approvals."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.routes._codex_elicitation import (
    _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD,
    parse_codex_elicitation_request,
)

LONG_COMMAND = "echo " + "x" * 2000
NETWORK_CONTEXT = {"host": "pypi.org", "protocol": "https"}
ADDITIONAL_PERMISSIONS = {"fileSystem": {"write": ["/repo/build"]}, "network": {"enabled": True}}


def _shell_command(params: dict[str, Any]) -> dict[str, Any]:
    request = parse_codex_elicitation_request(
        {"id": 7, "method": _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD, "params": params}
    )
    assert not request.too_long_to_review
    return request.params.model_dump()["shell_command"]


def test_a_long_command_carries_its_whole_shell_command_with_its_grants() -> None:
    shell_command = _shell_command(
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

    assert shell_command == {
        "command": LONG_COMMAND,
        "command_truncated": False,
        "purpose": "Install the package",
        "cwd": "/repo",
        "other_arguments": {
            "kind": "command",
            "networkApprovalContext": NETWORK_CONTEXT,
            "additionalPermissions": ADDITIONAL_PERMISSIONS,
            "environmentId": "env_1",
        },
    }


@pytest.mark.parametrize(
    ("params", "other_arguments"),
    [
        ({"command": "ls"}, {"kind": "command"}),
        (
            {"command": "ls", "networkApprovalContext": None, "additionalPermissions": None},
            {"kind": "command"},
        ),
        ({"command": "python", "kind": "writeStdin"}, {"kind": "writeStdin"}),
    ],
    ids=["no_context", "null_context", "stdin_write"],
)
def test_other_arguments_name_the_kind_and_only_the_grants_present(
    params: dict[str, Any], other_arguments: dict[str, Any]
) -> None:
    assert _shell_command(params)["other_arguments"] == other_arguments
