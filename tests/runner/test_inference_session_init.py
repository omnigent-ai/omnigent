"""A saved inference profile cannot be silently reassigned to another runner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.entities import Conversation
from omnigent.runner import create_runner_app
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _spec_resolver_returning,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["same", "different", "unconfigured-session", "unconfigured-runner"]
)
async def test_session_init_requires_the_runners_saved_profile(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {"harnesses": {"codex": {"provider": "gateway"}}},
    }
    runner_config = config if mode != "unconfigured-runner" else {}
    expected = config if mode != "unconfigured-session" else None
    if mode == "different":
        runner_config = {"providers": {"other": {"kind": "gateway"}}, "inference": {}}
    config_path = tmp_path / "inference.json"
    config_path.write_text(json.dumps(runner_config))
    monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(config_path))
    conversation = Conversation(
        id="inference-session",
        created_at=1,
        updated_at=1,
        agent_id="inference-agent",
        root_conversation_id="inference-session",
        inference_snapshot={"runtime_config": expected} if expected is not None else None,
    )
    payload = build_runner_session_init_payload(conversation, server_version="0.6.0")
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        response = await client.post("/v1/sessions", json=payload)
    if mode == "same":
        assert response.status_code == 201, response.text
        assert response.json()["inference_config_verified"] is True
        assert len(manager.get_client_calls) == 1
    else:
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "inference_config_mismatch"
        assert manager.get_client_calls == []


@pytest.mark.asyncio
async def test_bound_runner_rejects_legacy_init_without_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "inference.json"
    config_path.write_text(json.dumps({"providers": {"gateway": {"kind": "gateway"}}}))
    monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(config_path))
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions", json={"session_id": "legacy-session", "agent_id": "agent"}
        )
    assert response.status_code == 409, response.text
    assert manager.get_client_calls == []


@pytest.mark.asyncio
async def test_inference_mismatch_response_does_not_expose_exception_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from omnigent.runner.session_init_protocol import RunnerInferenceConfigMismatch

    monkeypatch.setattr(
        "omnigent.runner.session_init_protocol.validate_runner_inference_config",
        Mock(side_effect=RunnerInferenceConfigMismatch("private-path/credential-sentinel")),
    )
    conversation = Conversation(
        id="inference-session",
        created_at=1,
        updated_at=1,
        agent_id="inference-agent",
        root_conversation_id="inference-session",
    )
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json=build_runner_session_init_payload(conversation, server_version="0.6.0"),
        )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "error": "inference_config_mismatch",
        "detail": (
            "This runner has a different saved provider configuration; launch a new runner."
        ),
    }
    assert "credential-sentinel" not in response.text
    assert manager.get_client_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "remembered", "expected"),
    [
        ("plan", None, "plan"),
        ("bypassPermissions", "bypassPermissions", "bypassPermissions"),
        ("bypassPermissions", None, "default"),
    ],
)
async def test_claude_sdk_starts_in_the_mode_the_owner_chose(
    mode: str, remembered: str | None, expected: str
) -> None:
    label = "omnigent.claude_native.launch_permission_mode"
    conversation = Conversation(
        id="sdk-session",
        created_at=1,
        updated_at=1,
        agent_id="sdk-agent",
        root_conversation_id="sdk-session",
        terminal_launch_args=["--permission-mode", mode],
        labels={label: remembered} if remembered else {},
    )
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    spec = AgentSpec(
        spec_version=1,
        name="sdk-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
    )
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json=build_runner_session_init_payload(conversation, server_version="0.6.0"),
        )
    assert response.status_code == 201, response.text
    env = manager.get_client_calls[0][2]
    assert env is not None
    assert env["HARNESS_CLAUDE_SDK_PERMISSION_MODE"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("launch_args", "labels", "config", "expected"),
    [
        (
            ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
            {},
            {"permission_mode": "default"},
            {"approvalPolicy": "on-request", "sandbox": "read-only"},
        ),
        (
            None,
            {"omnigent.codex_native.bypass_sandbox": "1"},
            {},
            {"approvalPolicy": "never", "sandbox": "danger-full-access"},
        ),
        (None, {}, {"permission_mode": "default"}, {}),
        (
            None,
            {},
            {"permission_mode": "bypass"},
            {"approvalPolicy": "never", "sandbox": "danger-full-access"},
        ),
        (None, {}, {}, None),
    ],
)
async def test_codex_starts_in_the_approval_mode_the_owner_chose(
    launch_args: list[str] | None,
    labels: dict[str, str],
    config: dict[str, str],
    expected: dict[str, str] | None,
) -> None:
    conversation = Conversation(
        id="sdk-session",
        created_at=1,
        updated_at=1,
        agent_id="sdk-agent",
        root_conversation_id="sdk-session",
        terminal_launch_args=launch_args,
        labels=labels,
    )
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    spec = AgentSpec(
        spec_version=1,
        name="sdk-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex", **config}),
    )
    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions",
            json=build_runner_session_init_payload(conversation, server_version="0.6.0"),
        )
    assert response.status_code == 201, response.text
    env = manager.get_client_calls[0][2]
    assert env is not None
    assert json.loads(env.get("HARNESS_CODEX_PERMISSIONS", "null")) == expected
