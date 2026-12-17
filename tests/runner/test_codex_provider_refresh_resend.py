"""A Codex message refused under changed provider requirements is resent once, unseen."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import _FakeProcessManager, _runner_client, _sse
from tests.runner.test_claude_sign_in_hold import (
    _create_session,
    _message,
    _published,
    _RecordingServerClient,
    _sent_text,
    _TurnScriptHarness,
    _until,
)


def _policy_refusal(*, undelivered: bool = True) -> list[str]:
    error: dict[str, Any] = {
        "code": codex_native_bridge.CODEX_PROVIDER_POLICY_CHANGED_CODE,
        "message": "Codex rejected this message because your organization's model provider "
        "requirements changed after this session's Codex started.",
    }
    if undelivered:
        error["undelivered"] = True
    return [
        _sse({"type": "response.created", "response": {"id": "resp_refused"}}),
        _sse({"type": "response.failed", "response": {"status": "failed"}, "error": error}),
    ]


_DELIVERED = [
    _sse({"type": "response.created", "response": {"id": "resp_delivered"}}),
    _sse({"type": "response.completed", "response": {"id": "resp_delivered"}}),
]


@pytest.fixture(autouse=True)
def _quiet_codex_pane(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-native")


def _build_codex_app(scripts: list[list[str]]) -> tuple[FastAPI, _TurnScriptHarness]:
    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    harness = _TurnScriptHarness(scripts)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=_RecordingServerClient(),  # type: ignore[arg-type]
    )
    return app, harness


def _failures(app: FastAPI, sid: str) -> list[dict[str, Any]]:
    return [
        event
        for event in _published(app, sid)
        if event.get("type") == "response.failed"
        or (event.get("type") == "session.status" and event.get("status") == "failed")
    ]


@pytest.mark.asyncio
async def test_policy_refusal_is_resent_once_without_failing_the_turn() -> None:
    """The refused message goes out again at once and the chat never sees the refusal."""
    app, harness = _build_codex_app([_policy_refusal(), _DELIVERED])
    sid = uuid.uuid4().hex
    async with _runner_client(app) as client:
        await _create_session(client, sid)
        sent = await client.post(f"/v1/sessions/{sid}/events", json=_message("first"))
        assert sent.status_code == 202
        await _until(lambda: len(harness.posted_bodies) == 2 and sid not in app.state.active_turns)
        await asyncio.sleep(0.05)

    assert [_sent_text(body) for body in harness.posted_bodies] == ["first", "first"]
    # The resent message is recorded once in the turn history.
    resent_history = [item for item in harness.posted_bodies[1]["content"] if "content" in item]
    assert [item["content"][0]["text"] for item in resent_history].count("first") == 1
    assert not _failures(app, sid)
    assert not app.state.session_message_buffers.get(sid)


@pytest.mark.asyncio
async def test_refusal_of_the_resend_fails_instead_of_looping() -> None:
    """A new app-server that still refuses means the requirements reject the session."""
    app, harness = _build_codex_app([_policy_refusal(), _policy_refusal(), _DELIVERED])
    sid = uuid.uuid4().hex
    async with _runner_client(app) as client:
        await _create_session(client, sid)
        await client.post(f"/v1/sessions/{sid}/events", json=_message("first"))
        await _until(lambda: len(harness.posted_bodies) == 2 and sid not in app.state.active_turns)
        await asyncio.sleep(0.05)

    assert len(harness.posted_bodies) == 2
    (failed,) = [e for e in _published(app, sid) if e.get("type") == "response.failed"]
    assert failed["error"]["code"] == codex_native_bridge.CODEX_PROVIDER_POLICY_CHANGED_CODE


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["delivery-unproven", "sub-agent"])
async def test_refusal_that_cannot_be_resent_fails_at_once(case: str) -> None:
    """Without undelivered evidence, or for a sub-agent dispatch, nothing is resent."""
    refusal = _policy_refusal(undelivered=case != "delivery-unproven")
    app, harness = _build_codex_app([refusal, _DELIVERED])
    sid = uuid.uuid4().hex
    if case == "sub-agent":
        subagent_work.register_subagent_work(
            parent_session_id=uuid.uuid4().hex, child_session_id=sid, agent="w", title="c"
        )
    try:
        async with _runner_client(app) as client:
            await _create_session(client, sid)
            await client.post(f"/v1/sessions/{sid}/events", json=_message("first"))
            await _until(
                lambda: len(harness.posted_bodies) == 1 and sid not in app.state.active_turns
            )
            await asyncio.sleep(0.05)
    finally:
        subagent_work.unregister_subagent_work(sid)

    assert len(harness.posted_bodies) == 1
    assert [e for e in _published(app, sid) if e.get("type") == "response.failed"]
