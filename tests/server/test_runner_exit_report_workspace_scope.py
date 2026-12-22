"""Runner exit reports are scoped to the workspace of the host tunnel they arrived on.

The owner on a report is a bare e-mail, so under ``OMNIGENT_RUNNER_WORKSPACE_SCOPE=1`` a
same-named principal in another workspace must not read (or replace) it. Unset, a
cross-workspace read by the owner is returned and logged once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, cast

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.host.frames import HostHelloFrame, HostRunnerExitedFrame, encode_host_frame
from omnigent.runner.transports.ws_tunnel import registry as registry_module
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.host_registry import HostRegistry, RunnerExitReports
from omnigent.server.routes import host_tunnel
from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router

_OWNER = "alice@example.com"
_HOST_ID = "host_alice"
_EXIT_ERROR = "runner process exited with code 1"


@pytest.fixture
def enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE_SCOPE", "1")


@pytest.fixture
def not_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE_SCOPE", raising=False)


@pytest.fixture(autouse=True)
def _fresh_workspace_mismatch_reports() -> None:
    registry_module._reported_workspace_mismatches.clear()


def _exit_reports(workspace_id: int | None) -> RunnerExitReports:
    reports = RunnerExitReports()
    reports.record("runner_alice", "runner exited", _OWNER, workspace_id=workspace_id)
    return reports


def test_exit_report_is_visible_to_its_owner_in_its_workspace(enforced: None) -> None:
    with workspace_scope(7):
        assert _exit_reports(7).get_visible("runner_alice", _OWNER) == "runner exited"


def test_exit_report_is_hidden_from_another_workspace_when_enforced(enforced: None) -> None:
    with workspace_scope(8):
        assert _exit_reports(7).get_visible("runner_alice", _OWNER) is None


def test_exit_report_from_another_workspace_is_logged_but_returned_when_not_enforced(
    caplog: pytest.LogCaptureFixture, not_enforced: None
) -> None:
    reports = _exit_reports(7)
    with caplog.at_level(logging.WARNING), workspace_scope(8):
        assert reports.get_visible("runner_alice", _OWNER) == "runner exited"
        assert reports.get_visible("runner_alice", _OWNER) == "runner exited"
    assert caplog.text.count("Exit report for runner runner_alice from workspace 7") == 1


def test_exit_report_stays_hidden_from_another_owner(not_enforced: None) -> None:
    with workspace_scope(7):
        assert _exit_reports(7).get_visible("runner_alice", "bob@example.com") is None


def test_exit_report_without_a_workspace_keeps_the_owner_check_only(enforced: None) -> None:
    with workspace_scope(8):
        assert _exit_reports(None).get_visible("runner_alice", _OWNER) == "runner exited"


def test_unscoped_caller_sees_a_scoped_exit_report_when_enforced(enforced: None) -> None:
    # Background work outside a tenant scope keeps the owner-only comparison.
    assert _exit_reports(7).get_visible("runner_alice", _OWNER) == "runner exited"


def test_default_workspace_caller_sees_a_scoped_exit_report_when_enforced(
    enforced: None,
) -> None:
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        assert _exit_reports(7).get_visible("runner_alice", _OWNER) == "runner exited"


def test_hidden_exit_report_is_logged_once_when_enforced(
    caplog: pytest.LogCaptureFixture, enforced: None
) -> None:
    reports = _exit_reports(7)
    with caplog.at_level(logging.WARNING), workspace_scope(8):
        assert reports.get_visible("runner_alice", _OWNER) is None
        assert reports.get_visible("runner_alice", _OWNER) is None
    assert caplog.text.count("is hidden from workspace 8") == 1


def test_another_owners_exit_report_in_another_workspace_is_hidden_without_a_warning(
    caplog: pytest.LogCaptureFixture, not_enforced: None
) -> None:
    # The owner check hides it regardless of the workspace, so it is no rollout signal.
    with caplog.at_level(logging.WARNING), workspace_scope(8):
        assert _exit_reports(7).get_visible("runner_alice", "bob@example.com") is None
    assert "is visible to workspace" not in caplog.text


def test_report_from_another_workspace_does_not_replace_the_stored_one_when_enforced(
    enforced: None,
) -> None:
    reports = _exit_reports(7)
    reports.record("runner_alice", "from another workspace", _OWNER, workspace_id=8)
    with workspace_scope(7):
        assert reports.get_visible("runner_alice", _OWNER) == "runner exited"


def test_report_from_another_workspace_replaces_the_stored_one_when_not_enforced(
    not_enforced: None,
) -> None:
    reports = _exit_reports(7)
    reports.record("runner_alice", "newer report", _OWNER, workspace_id=8)
    with workspace_scope(8):
        assert reports.get_visible("runner_alice", _OWNER) == "newer report"


class _HostWs:
    """A host tunnel's server-side socket: delivers the host's frames, then disconnects."""

    def __init__(self, texts: list[str]) -> None:
        self._texts = list(texts)

    async def receive(self) -> dict[str, Any]:
        if self._texts:
            return {"type": "websocket.receive", "text": self._texts.pop(0)}
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_text(self, data: str) -> None:
        del data


def _receive_runner_exit(workspace_id: int) -> RunnerExitReports:
    """Run a host's runner-exited frame through the real host tunnel receive loop."""
    host_registry = HostRegistry()
    reports = RunnerExitReports()
    conn = host_registry.register(
        _HOST_ID,
        ws=cast(Any, _HostWs([])),
        hello=HostHelloFrame(
            version="0", frame_protocol_version=1, name="laptop", capabilities=[]
        ),
        owner=_OWNER,
        workspace_id=workspace_id,
    )
    frame = HostRunnerExitedFrame(runner_id="runner_alice", error=_EXIT_ERROR, had_connected=True)
    ws = _HostWs([encode_host_frame(frame)])
    with contextlib.suppress(WebSocketDisconnect):
        asyncio.run(
            host_tunnel._receive_loop(
                cast(Any, ws), conn, _HOST_ID, cast(Any, None), host_registry, reports, None, None
            )
        )
    return reports


def test_host_tunnel_records_a_tenant_workspace_on_the_exit_report(enforced: None) -> None:
    reports = _receive_runner_exit(7)
    with workspace_scope(7):
        assert reports.get_visible("runner_alice", _OWNER) == _EXIT_ERROR
    with workspace_scope(8):
        assert reports.get_visible("runner_alice", _OWNER) is None


def test_host_tunnel_records_the_default_workspace_as_no_tenant_scope(enforced: None) -> None:
    reports = _receive_runner_exit(DEFAULT_WORKSPACE_ID)
    with workspace_scope(8):
        assert reports.get_visible("runner_alice", _OWNER) == _EXIT_ERROR


def _status_client(reports: RunnerExitReports) -> TestClient:
    """A runner tunnel router with header auth; each request binds its ``X-Test-Workspace``."""
    app = FastAPI()

    @app.middleware("http")
    async def _bind_workspace(request: Any, call_next: Any) -> Any:
        workspace_id = int(request.headers.get("X-Test-Workspace", DEFAULT_WORKSPACE_ID))
        with workspace_scope(workspace_id):
            return await call_next(request)

    app.include_router(
        create_runner_tunnel_router(
            TunnelRegistry(),
            runner_exit_reports=reports,
            auth_provider=UnifiedAuthProvider("header", local_single_user=False),
        )
    )
    return TestClient(app)


def _status(client: TestClient, workspace_id: int, user: str) -> dict[str, Any]:
    response = client.get(
        "/runners/runner_alice/status",
        headers={"X-Forwarded-Email": user, "X-Test-Workspace": str(workspace_id)},
    )
    assert response.status_code == 200
    return cast(dict[str, Any], response.json())


def test_status_endpoint_shows_the_exit_report_to_its_owner_in_its_workspace(
    enforced: None,
) -> None:
    client = _status_client(_exit_reports(7))
    assert _status(client, 7, _OWNER)["error"] == "runner exited"


def test_status_endpoint_hides_the_exit_report_from_another_workspace_when_enforced(
    enforced: None,
) -> None:
    client = _status_client(_exit_reports(7))
    assert "error" not in _status(client, 8, _OWNER)


def test_status_endpoint_shows_the_exit_report_to_the_default_workspace_when_enforced(
    enforced: None,
) -> None:
    client = _status_client(_exit_reports(7))
    assert _status(client, DEFAULT_WORKSPACE_ID, _OWNER)["error"] == "runner exited"
