"""Uploaded agent bundles dry-run CEL policies against every event type."""

from __future__ import annotations

import pytest
import yaml

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.bundles import validate_agent_bundle
from tests.server.test_bundles import _make_bundle_bytes

_CEL = "omnigent.policies.builtins.cel.cel_policy"
_UNGUARDED = 'event.data.arguments.command == "rm" ? {"result": "DENY"} : null'
_GUARDED = (
    'event.type == "tool_call" && event.target == "Bash" '
    '&& event.data.arguments.command == "rm" ? {"result": "DENY"} : null'
)


def _bundle(expression: str, *, shape: str = "directory", sub_agent: bool = False) -> bytes:
    policy = {
        "block_rm": {
            "type": "function",
            "function": {"path": _CEL, "arguments": {"expression": expression}},
        }
    }
    config: dict[str, object] = {"name": "review_agent", "prompt": "hello"}
    if shape == "single_file":
        config["executor"] = {"harness": "claude-sdk"}
        config["policies"] = policy
        return _make_bundle_bytes({"agent.yaml": yaml.safe_dump(config)})
    config["spec_version"] = 1
    config["executor"] = {"type": "omnigent", "config": {"harness": "claude-sdk"}}
    config["guardrails"] = {"policies": policy}
    return _make_bundle_bytes({"config.yaml": yaml.safe_dump(config)})


@pytest.mark.parametrize("shape", ["single_file", "directory"])
def test_unguarded_cel_policy_rejected_with_policy_name(shape: str) -> None:
    with pytest.raises(OmnigentError) as raised:
        validate_agent_bundle(_bundle(_UNGUARDED, shape=shape), validate_policy_params=True)
    assert raised.value.code == ErrorCode.INVALID_INPUT
    message = str(raised.value)
    assert "block_rm" in message
    assert "request" in message  # names the event type that fails
    assert "rm" not in message.replace("block_rm", "").replace("arguments", "")


@pytest.mark.parametrize("shape", ["single_file", "directory"])
def test_guarded_cel_policy_accepted(shape: str) -> None:
    spec = validate_agent_bundle(_bundle(_GUARDED, shape=shape), validate_policy_params=True)
    assert spec.name == "review_agent"


def test_syntax_error_rejected() -> None:
    with pytest.raises(OmnigentError, match="block_rm"):
        validate_agent_bundle(_bundle("event.type =="), validate_policy_params=True)


def test_trusted_load_skips_dry_run() -> None:
    spec = validate_agent_bundle(_bundle(_UNGUARDED), enforce_handler_allowlist=False)
    assert spec.name == "review_agent"


def test_stored_bundle_reread_does_not_dry_run() -> None:
    """Re-reading a stored bundle (edits, redaction) must not start failing."""
    spec = validate_agent_bundle(_bundle(_UNGUARDED))
    assert spec.name == "review_agent"
