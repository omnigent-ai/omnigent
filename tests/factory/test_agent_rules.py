"""Launch policy for uploaded role specifications and their request metadata."""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.agent_rules import role_spec_launch_args
from omnigent.spec import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY


@pytest.mark.parametrize(
    ("mode", "labels", "launch_args", "allowed"),
    [
        ("plan", {}, None, True),
        ("bypassPermissions", {}, None, False),
        ("plan", {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, None, False),
        ("plan", {}, ["--extra-option"], False),
    ],
)
def test_uploaded_role_launch_settings_are_validated_together(
    mode: str, labels: dict[str, str], launch_args: list[str] | None, allowed: bool
) -> None:
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(
            type="omnigent", config={"harness": "claude-native", "permission_mode": mode}
        ),
    )
    if allowed:
        assert role_spec_launch_args(spec, labels, launch_args, "This role's child") == [
            "--permission-mode",
            "plan",
        ]
    else:
        with pytest.raises(OmnigentError) as rejected:
            role_spec_launch_args(spec, labels, launch_args, "This role's child")
        assert rejected.value.code == ErrorCode.INVALID_INPUT
