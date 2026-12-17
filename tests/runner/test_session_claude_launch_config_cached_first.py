"""Session launch config: cached catalog first, live refresh off the launch path."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
from tests.runner.conftest import _build_app_for_spec, _runner_client
from tests.runner.native_helpers import _harness_spec

_SESSION_ID = "6a416804870ed618cc8908f5cebab937"
_AGENT_ID = "880b5afda28ad55ff74cbeb9b5fc67fb"


def _config(opus: str) -> ClaudeNativeUcodeConfig:
    return ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_DEFAULT_OPUS_MODEL": opus},
        api_key_helper="printf token",
        model=opus,
        routable_models=(opus,),
    )


async def _session_resolver(
    monkeypatch: pytest.MonkeyPatch,
    resolve: Callable[..., ClaudeNativeUcodeConfig | None],
) -> tuple[Callable[[], Awaitable[ClaudeNativeUcodeConfig | None]], Any]:
    """Create a session and return the runner's per-session launch-config resolver."""
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", resolve
    )
    captured: dict[str, Any] = {}

    async def _capture(session_id: str, *_args: Any, **kwargs: Any) -> SessionResourceView:
        captured["resolver"] = kwargs["resolve_launch_config"]
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _capture
    )
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    return captured, app


async def _create_session(app: Any, session_id: str) -> None:
    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": _AGENT_ID}
        )
        assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_session_launch_config_returns_cached_and_refreshes_once_in_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_calls: list[int] = []
    cached_calls: list[int] = []

    def _resolve(*, spec: object, refresh_models: bool = True) -> ClaudeNativeUcodeConfig:
        if not refresh_models:
            cached_calls.append(1)
            return _config("cached-opus")
        live_calls.append(1)
        time.sleep(0.5)
        return _config("live-opus")

    captured, app = await _session_resolver(monkeypatch, _resolve)
    await _create_session(app, _SESSION_ID)
    resolver = captured["resolver"]

    started = time.monotonic()
    config = await resolver()
    elapsed = time.monotonic() - started

    assert config is not None and config.model == "cached-opus"
    assert config.routable_models == ("cached-opus",)
    assert elapsed < 0.25
    assert live_calls == []

    # A second session while the refresh is in flight does not schedule another.
    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions", json={"session_id": "b" * 32, "agent_id": _AGENT_ID}
        )
        assert resp.status_code == 201, resp.text
    await captured["resolver"]()
    await asyncio.sleep(0.8)

    assert live_calls == [1]
    assert len(cached_calls) == 2
    # The refresh swapped the untouched memo to the live config.
    assert (await resolver()).model == "live-opus"


@pytest.mark.asyncio
async def test_session_launch_config_awaits_live_when_no_cached_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []

    def _resolve(*, spec: object, refresh_models: bool = True) -> ClaudeNativeUcodeConfig:
        calls.append(refresh_models)
        if not refresh_models:
            return ClaudeNativeUcodeConfig(env={}, api_key_helper="printf token", model="fallback")
        return _config("live-opus")

    captured, app = await _session_resolver(monkeypatch, _resolve)
    await _create_session(app, _SESSION_ID)

    config = await captured["resolver"]()

    assert config is not None and config.model == "live-opus"
    assert calls == [False, True]
