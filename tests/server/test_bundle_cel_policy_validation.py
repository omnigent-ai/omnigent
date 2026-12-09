"""Uploaded agent bundles dry-run CEL policies against every event type."""

from __future__ import annotations

import pytest
import yaml

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.bundles import validate_agent_bundle
from tests.server.test_bundles import _make_bundle_bytes

_CEL = "omnigent.policies.builtins.cel.cel_policy"
_UNGUARDED = 'event.data.arguments.command == "rm" ? {"result": "DENY"} : null'
GUARDED = (
    'event.type == "tool_call" && event.target == "Bash" '
    '&& event.data.arguments.command == "rm" ? {"result": "DENY"} : null'
)
_SHAPES = ["single_file", "single_file_handler", "directory", "directory_handler", "child"]


def _policy(expression: str, *, handler_syntax: bool) -> dict[str, object]:
    if handler_syntax:
        return {"type": "function", "handler": _CEL, "factory_params": {"expression": expression}}
    return {
        "type": "function",
        "function": {"path": _CEL, "arguments": {"expression": expression}},
    }


def cel_bundle(expression: str, shape: str = "directory", *, name: str = "review_agent") -> bytes:
    """Build a bundle declaring policy ``block_rm`` in the given representation."""
    policy = {"block_rm": _policy(expression, handler_syntax=shape.endswith("_handler"))}
    config: dict[str, object] = {"name": name, "prompt": "hello"}
    if shape.startswith("single_file"):
        config["executor"] = {"harness": "claude-sdk"}
        config["policies"] = policy
        return _make_bundle_bytes({"agent.yaml": yaml.safe_dump(config)})
    config["spec_version"] = 1
    config["executor"] = {"type": "omnigent", "config": {"harness": "claude-sdk"}}
    if shape == "child":
        child = dict(config, name="child_agent", guardrails={"policies": policy})
        config["tools"] = {"agents": ["child_agent"]}
        return _make_bundle_bytes(
            {
                "config.yaml": yaml.safe_dump(config),
                "agents/child_agent/config.yaml": yaml.safe_dump(child),
            }
        )
    config["guardrails"] = {"policies": policy}
    return _make_bundle_bytes({"config.yaml": yaml.safe_dump(config)})


@pytest.mark.parametrize("shape", _SHAPES)
def test_unguarded_cel_policy_rejected_with_policy_name(shape: str) -> None:
    with pytest.raises(OmnigentError) as raised:
        validate_agent_bundle(cel_bundle(_UNGUARDED, shape), validate_policy_params=True)
    assert raised.value.code == ErrorCode.INVALID_INPUT
    message = str(raised.value)
    assert "block_rm" in message
    assert "request" in message  # names the event type that fails
    assert "rm" not in message.replace("block_rm", "").replace("arguments", "")


@pytest.mark.parametrize("shape", _SHAPES)
def test_guarded_cel_policy_accepted(shape: str) -> None:
    spec = validate_agent_bundle(cel_bundle(GUARDED, shape), validate_policy_params=True)
    assert spec.name == "review_agent"


@pytest.mark.parametrize(
    ("shape", "match"),
    [("directory", "block_rm"), ("single_file_handler", "block_rm")],
)
def test_syntax_error_rejected(shape: str, match: str) -> None:
    # The single-file loader compiles while parsing, before the policy check runs.
    with pytest.raises(OmnigentError, match=match):
        validate_agent_bundle(cel_bundle("event.type ==", shape), validate_policy_params=True)


def test_trusted_load_skips_dry_run() -> None:
    spec = validate_agent_bundle(
        cel_bundle(_UNGUARDED), enforce_handler_allowlist=False, validate_policy_params=True
    )
    assert spec.name == "review_agent"


def test_stored_bundle_reread_does_not_dry_run() -> None:
    """Re-reading a stored bundle (edits, redaction) must not start failing."""
    spec = validate_agent_bundle(cel_bundle(_UNGUARDED))
    assert spec.name == "review_agent"


@pytest.mark.parametrize("shape", ["function", "handler"])
def test_non_cel_policy_arguments_are_not_dry_run(shape: str) -> None:
    """Only CEL policies are checked: other factories keep accepting their documented arguments."""
    handler = "omnigent.policies.builtins.github.github_policy"
    arguments = {"deny_reason": "GitHub access is blocked."}
    policy: dict[str, object] = (
        {"type": "function", "function": {"path": handler, "arguments": arguments}}
        if shape == "function"
        else {"type": "function", "handler": handler, "factory_params": arguments}
    )
    config = {
        "spec_version": 1,
        "name": "review_agent",
        "prompt": "hello",
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "guardrails": {"policies": {"gh": policy}},
    }
    bundle = _make_bundle_bytes({"config.yaml": yaml.safe_dump(config)})
    spec = validate_agent_bundle(bundle, validate_policy_params=True)
    assert spec.name == "review_agent"


def _directory_bundle(arguments: object) -> bytes:
    function: dict[str, object] = {"path": _CEL}
    if arguments is not None:
        function["arguments"] = arguments
    config = {
        "spec_version": 1,
        "name": "review_agent",
        "prompt": "hello",
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "guardrails": {"policies": {"block_rm": {"type": "function", "function": function}}},
    }
    return _make_bundle_bytes({"config.yaml": yaml.safe_dump(config)})


@pytest.mark.parametrize(
    "arguments",
    [{1: "x", "other": "y"}, {"expression": GUARDED, 2: "x"}, {}, None],
    ids=["mixed-key-types", "int-key", "empty", "missing"],
)
def test_malformed_cel_arguments_are_invalid_input_not_server_errors(arguments: object) -> None:
    with pytest.raises(OmnigentError) as raised:
        validate_agent_bundle(_directory_bundle(arguments), validate_policy_params=True)
    assert raised.value.code == ErrorCode.INVALID_INPUT
    assert "block_rm" in str(raised.value)


def _single_file_handler_bundle(factory_params: object) -> bytes:
    config = {
        "name": "review_agent",
        "prompt": "hello",
        "executor": {"harness": "claude-sdk"},
        "policies": {
            "block_rm": {"type": "function", "handler": _CEL, "factory_params": factory_params}
        },
    }
    return _make_bundle_bytes({"agent.yaml": yaml.safe_dump(config)})


@pytest.mark.parametrize(
    "factory_params",
    [{}, {1: "x", "other": "y"}, {"expression": GUARDED, 2: "x"}],
    ids=["empty", "mixed-key-types", "int-key"],
)
def test_malformed_single_file_handler_arguments_name_the_policy(factory_params: object) -> None:
    with pytest.raises(OmnigentError) as raised:
        validate_agent_bundle(
            _single_file_handler_bundle(factory_params), validate_policy_params=True
        )
    assert raised.value.code == ErrorCode.INVALID_INPUT
    assert "block_rm" in str(raised.value)


@pytest.mark.parametrize("exc", [TypeError("secret detail"), ValueError("secret detail")])
def test_unexpected_validator_error_is_named_and_not_echoed(
    exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(handler: str, params: object) -> str | None:
        raise exc

    monkeypatch.setattr("omnigent.policies.registry.validate_factory_params", boom)
    with pytest.raises(OmnigentError) as raised:
        validate_agent_bundle(cel_bundle(GUARDED), validate_policy_params=True)
    assert raised.value.code == ErrorCode.INVALID_INPUT
    assert "block_rm" in str(raised.value)
    assert "secret detail" not in str(raised.value)
