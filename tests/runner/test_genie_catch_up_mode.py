"""A Genie session's reconnect catch-up turn spawns the harness in the session's own mode."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omnigent.runner.app import create_runner_app
from tests.runner.conftest import _FakeProcessManager
from tests.runner.test_suppress_recovery_turn import (
    SESSION_ID,
    _CatchUpServerClient,
    _runner_client,
    _ScriptedHarnessClient,
    _session_init_payload,
    _sse,
)
from tests.runtime.test_provider_spawn_env import _make_spec


class _GenieLaunchArgsServerClient(_CatchUpServerClient):
    """A session whose launch args select Full Access, with one missed user item."""

    async def get(self, url: str, **kwargs: Any) -> _CatchUpServerClient._Resp:
        if url.rstrip("/") == f"/v1/sessions/{SESSION_ID}":
            return self._Resp({"terminal_launch_args": ["--genie-permission-mode", "full-access"]})
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
async def test_catch_up_turn_spawns_genie_in_the_session_launch_arg_mode() -> None:
    from omnigent.runner.app import _session_histories_ref

    server_client = _GenieLaunchArgsServerClient()
    spec = _make_spec(harness="genie")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    pm = _FakeProcessManager(_ScriptedHarnessClient(sse_frames))

    async def _resolver(agent_id: str, session_id: str | None = None) -> Any:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions", json=_session_init_payload(suppress_recovery_turn=True)
        )
        assert init_resp.status_code == 201, init_resp.text

        _session_histories_ref[SESSION_ID] = []
        server_client.expose_item = True
        spawns_before_catch_up = len(pm.get_client_calls)
        try:
            await app.state.catch_up_scan()
            for _ in range(100):
                if len(pm.get_client_calls) > spawns_before_catch_up:
                    break
                await asyncio.sleep(0.01)
        finally:
            _session_histories_ref.pop(SESSION_ID, None)

    assert len(pm.get_client_calls) > spawns_before_catch_up, "catch-up turn spawned no harness"
    _conv, _harness, env = pm.get_client_calls[-1]
    assert env is not None
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == "full-access"
