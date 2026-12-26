"""A Genie turn with no mode of its own (catch-up, crash recovery) runs in the session's mode."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from omnigent.runner.app import create_runner_app
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from tests.runner.conftest import _FakeProcessManager
from tests.runner.test_suppress_recovery_turn import (
    AGENT_ID,
    SESSION_ID,
    _CatchUpServerClient,
    _HistoryServerClient,
    _init_rows,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runtime.test_provider_spawn_env import _make_spec


class _RecordingServerClient(_CatchUpServerClient):
    """The catch-up fake, recording which URLs the runner reads."""

    def __init__(self) -> None:
        super().__init__()
        self.get_urls: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> _CatchUpServerClient._Resp:
        self.get_urls.append(url)
        return await super().get(url, **kwargs)


def _init_payload(launch_args: list[str] | None) -> dict[str, Any]:
    """A session init whose snapshot carries *launch_args*."""
    from omnigent.entities import Conversation

    conv = Conversation(
        id=SESSION_ID,
        agent_id=AGENT_ID,
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id=SESSION_ID,
        terminal_launch_args=launch_args,
    )
    return build_runner_session_init_payload(
        conv, server_version="0.0.0-test", suppress_recovery_turn=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("launch_args", "expected"),
    [
        (["--genie-permission-mode", "ask-for-approval"], "ask-for-approval"),
        (["--genie-permission-mode", "approve-for-me"], "approve-for-me"),
        # Unflagged: a session from before Genie had modes keeps running with full access.
        (None, "full-access"),
    ],
)
async def test_a_catch_up_turn_spawns_genie_in_the_sessions_mode(
    launch_args: list[str] | None, expected: str
) -> None:
    from omnigent.runner.app import _session_histories_ref

    server_client = _RecordingServerClient()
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
        init_resp = await client.post("/v1/sessions", json=_init_payload(launch_args))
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
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == expected
    # The mode comes from init: catch-up makes no session read of its own.
    assert not any(
        url.rstrip("/") == f"/v1/sessions/{SESSION_ID}" for url in server_client.get_urls
    )


@pytest.mark.asyncio
async def test_a_crash_recovery_turn_spawns_genie_in_the_sessions_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Init's recovery turn from history carries no mode, so it takes the snapshot's."""
    spec = _make_spec(harness="genie")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(harness)

    async def _resolver(agent_id: str, session_id: str | None = None) -> Any:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_HistoryServerClient(),  # type: ignore[arg-type]
    )
    payload = _init_payload(["--genie-permission-mode", "ask-for-approval"])
    payload["session_init"]["suppress_recovery_turn"] = False
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post("/v1/sessions", json=payload)
        assert init_resp.status_code == 201, init_resp.text
        for _ in range(100):
            if harness.posted_bodies:
                break
            await asyncio.sleep(0.01)

    # The recovery turn itself reached Genie, so the spawn below served it, not just init.
    assert _init_rows(caplog)[0]["recovery_turn"] == "history_resume"
    assert len(harness.posted_bodies) == 1, "the recovery turn never reached the harness"
    assert pm.get_client_calls, "the recovery turn spawned no harness"
    modes = {env["HARNESS_GENIE_PERMISSION_MODE"] for _conv, _harness, env in pm.get_client_calls}
    assert modes == {"ask-for-approval"}


class _LegacySessionServerClient(_RecordingServerClient):
    """A legacy server: init carries no snapshot, so the runner reads the session itself."""

    def __init__(self, session_status: int, session_body: dict[str, Any]) -> None:
        super().__init__()
        self._session_status = session_status
        self._session_body = session_body

    async def get(self, url: str, **kwargs: Any) -> _CatchUpServerClient._Resp:
        if url.rstrip("/") == f"/v1/sessions/{SESSION_ID}":
            self.get_urls.append(url)
            response = self._Resp(self._session_body)
            response.status_code = self._session_status
            return response
        return await super().get(url, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            200,
            {"terminal_launch_args": ["--genie-permission-mode", "approve-for-me"]},
            "approve-for-me",
        ),
        (200, {}, "full-access"),
        # A failed read can't show the session is unflagged, so it asks.
        (500, {}, "ask-for-approval"),
        (200, {"terminal_launch_args": ["--genie-permission-mode", None]}, "ask-for-approval"),
    ],
)
async def test_a_legacy_init_reads_the_mode_from_the_session_or_asks(
    status: int, body: dict[str, Any], expected: str
) -> None:
    from omnigent.runner.app import _session_histories_ref

    server_client = _LegacySessionServerClient(status, body)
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
            "/v1/sessions",
            json={"session_id": SESSION_ID, "agent_id": AGENT_ID, "sub_agent_name": None},
        )
        assert init_resp.status_code in (200, 201), init_resp.text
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
    assert env["HARNESS_GENIE_PERMISSION_MODE"] == expected
