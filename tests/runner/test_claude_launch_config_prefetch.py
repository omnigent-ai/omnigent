"""Session init starts a claude-native session's provider resolution before its terminal launch."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.runner import create_runner_app
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests.budgets import budget
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient

_SESSION_ID = "5d1c0b7a9e3f4a2b8c6d4e0f1a2b3c4d"
_AGENT_ID = "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c"


@pytest.mark.asyncio
async def test_claude_native_init_starts_the_launch_config_resolution_before_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch joins the resolution that init started, and nothing resolves it twice.

    Resolving a claude-native launch config can be a live provider lookup, and the launch
    waits for it before starting Claude's terminal. Init starts it as soon as it knows the
    agent spec, so the lookup overlaps the rest of init instead of following it.
    """
    spec = AgentSpec(
        spec_version=1,
        name="claude_code",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )
    resolved = object()
    resolving = threading.Event()
    release = threading.Event()
    resolutions: list[AgentSpec | None] = []

    def _resolve(*, spec: AgentSpec | None, refresh_models: bool = True) -> Any:
        del refresh_models
        resolutions.append(spec)
        resolving.set()
        release.wait(timeout=budget(30))
        return resolved

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", _resolve
    )

    async def _spec_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    seen: dict[str, Any] = {}

    async def _launch(ctx: Any) -> SessionResourceView:
        # Give an already-started resolution time to reach its worker thread; one that
        # has not started by now only starts when this launch asks for the config.
        deadline = time.monotonic() + budget(5)
        while not resolving.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        seen["resolving_before_launch_asked"] = resolving.is_set()
        consumer = asyncio.ensure_future(ctx.resolve_launch_config())
        await asyncio.sleep(0)
        # Still blocked in the lookup: the launch joined the in-flight resolution.
        seen["joined_in_flight"] = not consumer.done()
        release.set()
        seen["config"] = await consumer
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=ctx.session_id,
            name="claude:main",
        )

    monkeypatch.setattr("omnigent.runner.native._launch_claude", _launch)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_spec_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions", json={"session_id": _SESSION_ID, "agent_id": _AGENT_ID}
        )
    release.set()

    assert response.status_code == 201, response.text
    assert seen["resolving_before_launch_asked"], (
        "the claude launch had to start its own launch-config resolution"
    )
    assert seen["joined_in_flight"]
    assert seen["config"] is resolved
    assert resolutions == [spec]
