"""
Integration tests for ``GET /v1/hosts/{id}/filesystem`` and
``GET /v1/hosts/{id}/filesystem/{path}``.

Wires up a real host tunnel + REST router pair, drives a fake host
that auto-replies to ``host.list_dir`` frames, and exercises the
endpoint's contract end-to-end. The REST shape mirrors the existing
session-scoped filesystem endpoint
(``GET /v1/sessions/{id}/resources/environments/default/filesystem``)
so the Web UI's existing tree component can be reused with a different
URL prefix.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    HostHelloFrame,
    HostListDirFrame,
    HostListDirResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.routes.skills import create_skills_router
from omnigent.server.single_flight import PollSingleFlightMiddleware
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from tests.server.helpers import websocket_scope as _websocket_scope

# Interim: any test using the ``fs_setup`` mock host tunnel can flake
# with a 409 "host is offline" under parallel CI load (mock-WS starved
# and deregistered). Module-wide because a worksteal change spread the
# flake beyond ``root_forwards_tilde``. Tests are
# sub-second; remove once the liveness race is fixed.
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.flaky(reruns=2, reruns_delay=1),
]

_HOST_ID = "9ab0645ef9c07bb922a404d4ec2466a9"
_HOST_NAME = "fs-test-laptop"


def _hello_text(name: str = _HOST_NAME) -> str:
    """Encode a hello frame for tests.

    :param name: Host name reported in the hello frame.
    :returns: JSON-encoded hello frame.
    """
    return encode_host_frame(
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name=name,
        )
    )


@pytest.fixture()
def fs_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """
    App with host tunnel + REST routes for filesystem-browse tests.

    :param db_uri: SQLite URI fixture.
    :returns: (app, registry, host_store, conv_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, host_store),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(registry, host_store, conv_store),
        prefix="/v1",
    )

    app.include_router(create_skills_router(registry, host_store, conv_store), prefix="/v1")

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """Convert application errors to structured JSON responses."""
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app, registry, host_store, conv_store


@pytest.fixture()
async def fs_setup(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> AsyncIterator[
    tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ]
]:
    """
    Connect a mock host and start an auto-replier for list_dir frames.

    Tests register fake replies in ``replies`` (path → reply dict)
    before calling the REST endpoint. The auto-replier consumes
    frames the route layer pushes through the registry, decodes
    them, and resolves the matching pending future — mirroring
    what host_tunnel.py does in production.

    :param fs_app: The fixture above.
    :returns: Async iterator yielding the wired-up state.
    """
    app, registry, _hs, _cs = fs_app
    path = f"/v1/hosts/{_HOST_ID}/tunnel"
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=1.0)
    assert accepted["type"] == "websocket.accept"
    await comm.send_input({"type": "websocket.receive", "text": _hello_text()})
    while registry.get(_HOST_ID) is None:
        await asyncio.sleep(0.01)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    replies: dict[str, dict[str, Any]] = {}

    async def _drain() -> None:
        """Drain outbound WS frames from the communicator and reply.

        The route enqueues frames on ``conn.outbound_queue``; the
        host tunnel's ``_sender_loop`` then forwards them to the
        WebSocket as ``websocket.send`` events. We pop those
        events from the communicator's output queue, decode each
        list_dir frame, and feed the configured reply back as a
        ``websocket.receive`` event — which the route's receive
        loop turns into a resolved future.

        Runs until fixture teardown cancels the task.
        """
        while True:
            output = await comm.receive_output(timeout=None)
            if output.get("type") != "websocket.send":
                continue
            text = output.get("text")
            if not isinstance(text, str):
                continue
            frame = decode_host_frame(text)
            if isinstance(frame, HostSkillsFrame):
                reply = replies[f"skills:{frame.harness}:{frame.path}"]
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostSkillsResultFrame(
                                request_id=frame.request_id,
                                status=reply.get("status", "ok"),
                                skills=reply.get("skills", []),
                                error=reply.get("error"),
                                error_code=reply.get("error_code"),
                                warnings=reply.get("warnings", []),
                            )
                        ),
                    }
                )
                continue
            if isinstance(frame, HostModelOptionsFrame):
                reply = replies.get(f"model:{frame.harness}", {})
                if frame.accepts_pending and "pending" in reply:
                    # A check still running at the host's pending budget.
                    reply = reply["pending"]
                replies.setdefault(f"model-refresh:{frame.harness}", {}).setdefault(
                    "seen", []
                ).append(frame.refresh)
                replies.setdefault(f"model-accepts-pending:{frame.harness}", {}).setdefault(
                    "seen", []
                ).append(frame.accepts_pending)
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostModelOptionsResultFrame(
                                request_id=frame.request_id,
                                status=reply.get("status", "ok"),
                                models=reply.get("models", []),
                                routable_models=reply.get("routable_models", []),
                                error=reply.get("error"),
                                reason=reply.get("reason"),
                                retry_after_s=reply.get("retry_after_s"),
                            )
                        ),
                    }
                )
                continue
            if not isinstance(frame, HostListDirFrame):
                continue
            reply = replies.get(frame.path)
            if reply is None:
                # Default reply: path missing. Tests must register
                # a reply for every path they expect to be queried.
                reply_frame = HostListDirResultFrame(
                    request_id=frame.request_id,
                    status="ok",
                    error="path does not exist",
                )
            else:
                reply_frame = HostListDirResultFrame(
                    request_id=frame.request_id,
                    status=reply.get("status", "ok"),
                    entries=reply.get("entries", []),
                    has_more=reply.get("has_more", False),
                    error=reply.get("error"),
                )
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(reply_frame),
                }
            )

    drain_task = asyncio.create_task(_drain())
    try:
        yield app, registry, comm, replies, drain_task
    finally:
        drain_task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await drain_task
        finally:
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5.0)


# ── Happy path ──────────────────────────────────────────


async def test_list_filesystem_survives_idle_mock_host(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An idle mock host stays connected until fixture teardown."""
    app, registry, comm, replies, _drain = fs_setup
    replies["~"] = {"entries": []}
    await asyncio.sleep(0.75)
    assert not comm.future.done()
    assert registry.get(_HOST_ID) is not None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem")
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "reply,status,expected",
    [
        (
            {"skills": [{"name": "toolkit:review", "description": "Review changes"}]},
            200,
            {
                "skills": [
                    {
                        "name": "toolkit:review",
                        "description": "Review changes",
                        "display_name": None,
                    }
                ],
                "warnings": [],
            },
        ),
        (
            {"skills": [{"name": "ste", "description": "STE", "display_name": "Simplified STE"}]},
            200,
            {
                "skills": [
                    {"name": "ste", "description": "STE", "display_name": "Simplified STE"}
                ],
                "warnings": [],
            },
        ),
        ({"skills": []}, 200, {"skills": [], "warnings": []}),
        (
            {
                "skills": [],
                "warnings": ["Codex plugin skills unavailable: `codex plugin list` exited 1"],
            },
            200,
            {
                "skills": [],
                "warnings": ["Codex plugin skills unavailable: `codex plugin list` exited 1"],
            },
        ),
        (
            {"status": "failed", "error_code": "not_directory", "error": "directory missing"},
            404,
            {"detail": "directory missing"},
        ),
        (
            {"status": "failed", "error_code": "invalid_path", "error": "invalid directory"},
            400,
            {"detail": "invalid directory"},
        ),
        (
            {"status": "failed", "error_code": "discovery_failed", "error": "discovery failed"},
            502,
            {"detail": "discovery failed"},
        ),
        (
            {"status": "failed", "error_code": "rate_limited", "error": "try again shortly"},
            503,
            {"detail": "try again shortly"},
        ),
    ],
)
async def test_host_skills_round_trip_without_session(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    reply: dict[str, Any],
    status: int,
    expected: dict[str, Any],
) -> None:
    app, registry, _comm, replies, _drain = fs_setup
    replies["skills:claude-sdk:~/project with spaces"] = reply
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude", "path": "~/project with spaces"},
        )
    assert response.status_code == status, response.text
    assert response.json() == expected
    conn = registry.get(_HOST_ID)
    assert conn is not None
    assert conn.pending_skills == {}


@pytest.mark.parametrize("params", [{}, {"path": ""}])
async def test_host_skills_requires_directory(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    params: dict[str, str],
) -> None:
    app, _registry, _host_store, _conv_store = fs_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude-native", **params},
        )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "host_state,status", [("missing", 404), ("offline", 409), ("other_replica", 400)]
)
async def test_host_skills_requires_connected_host(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    host_state: str,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.server.routes._host_launch._deployment_is_sharded", lambda: True)
    app, registry, host_store, _conv_store = fs_app
    if host_state != "missing":
        host_store.upsert_on_connect(_HOST_ID, "test-host", "local")
        if host_state == "offline":
            host_store.set_offline(_HOST_ID)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude-native", "path": "~"},
        )
    assert response.status_code == status, response.text
    assert registry.get(_HOST_ID) is None


@pytest.mark.parametrize("share_polls", [False, True])
async def test_host_model_options_returns_prelaunch_catalog(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    monkeypatch: pytest.MonkeyPatch,
    share_polls: bool,
) -> None:
    """The REST endpoint proxies the selected host's launch catalog."""
    app, registry, _comm, replies, _drain = fs_setup
    poll_app = PollSingleFlightMiddleware(app, enabled=share_polls)
    sent: list[str] = []
    send_text = registry.send_text

    # Count the transport work without replacing the route or the host round trip.
    def record_send(conn: HostConnection, data: str) -> None:
        if isinstance(decode_host_frame(data), HostModelOptionsFrame):
            sent.append(data)
        send_text(conn, data)

    monkeypatch.setattr(registry, "send_text", record_send)
    replies["model:claude-native"] = {
        "models": [
            {
                "id": "sonnet",
                "model": "system.ai.claude-sonnet-4-6[1m]",
                "displayName": "Sonnet 4.6",
            }
        ],
        "routable_models": ["system.ai.claude-sonnet-4-6[1m]"],
    }

    async with AsyncClient(
        transport=ASGITransport(app=poll_app), base_url="http://test"
    ) as client:
        path = f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options"
        responses = await asyncio.gather(*(client.get(path) for _ in range(20)))
        assert len(sent) == (1 if share_polls else 20)
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
        # Sharing ends with the response; a later poll still asks the host.
        later = await client.get(path)
        assert later.status_code == 200
        assert later.json() == responses[0].json()
        assert len(sent) == (2 if share_polls else 21)

    assert responses[0].json() == {
        "models": [
            {
                "id": "sonnet",
                "model": "system.ai.claude-sonnet-4-6[1m]",
                "displayName": "Sonnet 4.6",
            }
        ],
        # The frame's routable set reaches the web client instead of being
        # dropped at the route boundary.
        "routable_models": ["system.ai.claude-sonnet-4-6[1m]"],
        # A healthy catalog has no reason to report.
        "error": None,
        "status": "ready",
        "reason": None,
        "retry_after_s": None,
    }


@pytest.mark.parametrize(
    ("harness", "host_answer", "expected"),
    [
        pytest.param(
            "codex-native",
            {"error": "the codex model probe failed — see the host log"},
            {
                "status": "unavailable",
                "reason": "probe_failed",
                "error": "the codex model probe failed — see the host log",
                "retry_after_s": None,
            },
            id="older-host-probe-failure",
        ),
        pytest.param(
            "codex",
            {"error": "model options are unsupported for harness 'codex'"},
            {
                "status": "unsupported",
                "reason": "unsupported_harness",
                "error": "Uses the default model.",
                "retry_after_s": None,
            },
            id="older-host-unsupported-harness",
        ),
        pytest.param(
            "claude-native",
            {
                "error": "Loading models…",
                "reason": "probe_pending",
                "retry_after_s": 5.0,
            },
            {
                "status": "pending",
                "reason": "probe_pending",
                "error": "Loading models…",
                "retry_after_s": 5.0,
            },
            id="check-still-running",
        ),
        pytest.param(
            "claude-native",
            {
                "error": "Couldn't load models.",
                "reason": "probe_timeout",
                "retry_after_s": 58.5,
            },
            {
                "status": "unavailable",
                "reason": "probe_timeout",
                "error": "Couldn't load models.",
                "retry_after_s": 58.5,
            },
            id="check-timed-out",
        ),
    ],
)
async def test_host_model_options_without_a_catalog_answers_why(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    harness: str,
    host_answer: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """A host that answered without a catalog is a 200 saying why, from old hosts too."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies[f"model:{harness}"] = {"status": "failed", **host_answer}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/{harness}/model-options")

    assert resp.status_code == 200
    assert resp.json() == {"models": [], "routable_models": [], **expected}


async def test_host_model_options_unrecognized_host_answer_is_bad_gateway(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An answer the server can't read stays a gateway error."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:codex-native"] = {"status": "exploded", "error": "?"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/codex-native/model-options")

    assert resp.status_code == 502
    assert resp.json() == {"detail": "host model-options answer not understood"}


async def test_host_model_options_refresh_asks_the_host_to_check_again(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """``?refresh=true`` reaches the host; a plain lookup doesn't force a check."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:claude-native"] = {"models": [{"id": "sonnet"}]}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        plain = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options")
        forced = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options?refresh=true"
        )

    assert (plain.status_code, forced.status_code) == (200, 200)
    assert plain.json()["models"] == forced.json()["models"] == [{"id": "sonnet"}]
    assert replies["model-refresh:claude-native"]["seen"] == [False, True]


async def test_only_the_picker_route_takes_still_checking_answers(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The picker re-asks after "still checking"; a sleeping session's catalog load waits."""
    from omnigent.server.routes._sessions import helpers

    app, reg, _comm, replies, _drain = fs_setup
    replies["model:claude-native"] = {"models": [{"id": "sonnet"}]}
    monkeypatch.setattr(helpers, "get_server_host_registry", lambda: reg)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        picker = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options",
            headers={"X-Omnigent-Accepts-Pending": "1"},
        )
    session_rows = await helpers._host_model_options_via_registry(_HOST_ID, "claude-native")

    assert picker.json()["models"] == session_rows == [{"id": "sonnet"}]
    assert replies["model-accepts-pending:claude-native"]["seen"] == [True, False]


async def test_only_a_client_that_re_asks_hears_still_checking(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An older web bundle waits for a check that outlasts the host's pending budget.

    The check is still running when the host's pending budget ends and finishes
    before the server's deadline. An older bundle can't re-ask after "still
    checking", so its request (no opt-in) gets the catalog; a client that opts
    in hears ``pending``.
    """
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:claude-native"] = {
        "models": [{"id": "sonnet"}],
        "pending": {
            "status": "failed",
            "error": "Loading models…",
            "reason": "probe_pending",
            "retry_after_s": 5.0,
        },
    }
    url = f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        older = await client.get(url)
        opted_in = await client.get(url, headers={"X-Omnigent-Accepts-Pending": "1"})

    assert (older.status_code, opted_in.status_code) == (200, 200)
    assert (older.json()["status"], older.json()["models"]) == ("ready", [{"id": "sonnet"}])
    assert (opted_in.json()["status"], opted_in.json()["reason"]) == ("pending", "probe_pending")
    assert replies["model-accepts-pending:claude-native"]["seen"] == [False, True]


async def test_host_model_options_reports_probe_error_without_500(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An empty catalog carries the host's reason instead of failing the request.

    The host answers ``status="ok"`` with no models and an ``error`` string
    explaining why (a failed probe is not a transport failure, so it is not a
    502). The reason has to survive response serialization — a response model
    that does not declare ``error`` drops the explanation, and a route
    annotated ``dict[str, list[Any]]`` rejected the string outright as a 500.
    """
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:codex-native"] = {
        "status": "ok",
        "models": [],
        "routable_models": [],
        "error": "the codex model probe failed — see the host log",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex-native/model-options",
        )

    assert resp.status_code == 200
    assert resp.json() == {
        "models": [],
        "routable_models": [],
        "error": "the codex model probe failed — see the host log",
        "status": "empty",
        "reason": None,
        "retry_after_s": None,
    }


async def test_list_filesystem_returns_paginated_entries(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify the endpoint returns the runner-compatible response shape:
    ``{"object": "list", "data": [...], "has_more": bool}``.

    Without this match, the Web UI's existing
    ``fetchWorkspaceDirectory`` hook would fail to parse the
    response (different field names) and the picker would render
    no entries.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["/Users/corey/projects"] = {
        "entries": [
            HostListDirEntry(
                name="src",
                path="/Users/corey/projects/src",
                type="directory",
                bytes=None,
                modified_at=1779980000,
            ),
            HostListDirEntry(
                name="README.md",
                path="/Users/corey/projects/README.md",
                type="file",
                bytes=42,
                modified_at=1779980100,
            ),
        ],
        "has_more": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/projects")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["object"] == "list"
    assert payload["has_more"] is False
    names = [entry["name"] for entry in payload["data"]]
    assert names == ["src", "README.md"]
    # Type field present and correct so the Web UI can pick the
    # right icon.
    types = [entry["type"] for entry in payload["data"]]
    assert types == ["directory", "file"]


async def test_list_filesystem_root_forwards_tilde(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that the empty-path endpoint forwards ``~`` to the host.

    Per ``designs/SESSION_WORKSPACE_SELECTION.md``: the host is the
    source of truth for ``~``; the server passes tildes through
    unchanged. The fixture's reply table is keyed by the path the
    server sent, so a ``~`` key matching a successful response
    proves the forward.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["~"] = {
        "entries": [
            HostListDirEntry(
                name="projects",
                path="/Users/corey/projects",
                type="directory",
                bytes=None,
                modified_at=1779980200,
            ),
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # No trailing path → server forwards ~.
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["name"] == "projects"


async def test_list_filesystem_tilde_path_forwards_unchanged(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that ``~/projects`` in the URL reaches the host as
    ``~/projects`` (not URL-decoded into something else, not
    server-expanded).

    Pairs with the previous test to fully pin the tilde-forwarding
    contract — covering both the empty-path-defaults-to-~ case
    and the explicit-tilde-in-path case.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["~/projects"] = {
        "entries": [
            HostListDirEntry(
                name="myapp",
                path="/Users/corey/projects/myapp",
                type="directory",
                bytes=None,
                modified_at=1779980300,
            ),
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/~/projects")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["name"] == "myapp"


# ── Error paths ─────────────────────────────────────────


async def test_list_filesystem_unknown_host_returns_404(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a request for a host that doesn't exist returns 404.

    The route must look the host up in the host_store first; an
    unauthenticated probe for a non-existent host shouldn't reveal
    other hosts' existence either.
    """
    app, _reg, _hs, _cs = fs_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/7139b7e896ef9478abca6480107d1677/filesystem")
    assert resp.status_code == 404


async def test_list_filesystem_offline_host_returns_409(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a request for an offline host returns 409.

    The host record exists in the DB but is offline and not in the registry
    — list_dir requires a live tunnel so the only sensible
    response is "host is offline" (409 Conflict, mirroring the
    launch endpoint).
    """
    app, _reg, host_store, _cs = fs_app
    # Persist the host record as offline and never register a tunnel.
    host_store.upsert_on_connect(
        host_id="3d9665477127e41f42de3f4109418173",
        name="offline-host",
        user_id="local",
    )
    host_store.set_offline("3d9665477127e41f42de3f4109418173")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/3d9665477127e41f42de3f4109418173/filesystem")
    assert resp.status_code == 409


async def test_list_filesystem_missing_path_returns_404(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that browsing a non-existent path on the host returns 404.

    The host returns ``status: "ok", error: "path does not exist"``;
    the route must distinguish that from a successful empty
    listing and surface it as 404 so the Web UI can render a
    "not found" state.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    # No reply registered for this path → fixture returns the
    # default "path does not exist" reply.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/missing")
    assert resp.status_code == 404
    assert "path does not exist" in resp.text


async def test_list_filesystem_host_io_failure_returns_502(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify ``status: "failed"`` from the host surfaces as 502.

    Distinguishes legitimate "missing path" (404) from
    server-side I/O errors (502 Bad Gateway). Without this, the
    Web UI couldn't tell whether to retry or surface a permanent
    error.
    """
    app, _reg, _comm, replies, _drain = fs_setup
    replies["/Users/corey/io_fail"] = {
        "status": "failed",
        "error": "scandir failed: I/O error",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/io_fail")
    assert resp.status_code == 502


async def test_list_filesystem_nul_byte_in_path_returns_400(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify NUL byte in path is rejected with 400 before reaching
    the host.

    A NUL byte would never make it through ``os.scandir`` cleanly
    on the host, but rejecting it at the route layer is cheaper
    and surfaces a clearer error than a generic OSError.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/foo%00bar")
    assert resp.status_code == 400


# ── Auth / multi-user ───────────────────────────────────


async def test_list_filesystem_owner_check_blocks_other_users(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify the owner check returns 403 when an authenticated caller
    is not the host owner.

    ``designs/SESSION_WORKSPACE_SELECTION.md`` "Security surface":
    the endpoint exposes the entire host filesystem to the host
    owner, and v1 deliberately does not extend it to non-owner
    users. This test pins that contract: a host owned by alice,
    accessed with bob's identity → 403.
    """
    from omnigent.server.auth import AuthProvider

    _app, _reg, host_store, conv_store = fs_app
    # Re-mount routes with an auth provider that returns the
    # X-Test-User header. Mirrors the pattern in test_hosts_api.py.

    class _Stub(AuthProvider):
        """Stub auth provider that reads X-Test-User from request.

        :returns: User id from the header, or ``None``.
        """

        def get_user_id(self, request: Any) -> str | None:
            """Extract user id from the X-Test-User header.

            :param request: FastAPI Request or WebSocket.
            :returns: Header value or ``None``.
            """
            return request.headers.get("X-Test-User")

    auth = _Stub()
    auth_app = FastAPI()
    registry = HostRegistry()
    auth_app.include_router(
        create_host_tunnel_router(registry, host_store, auth_provider=auth),
        prefix="/v1",
    )
    auth_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
        ),
        prefix="/v1",
    )

    # Persist a host owned by alice.
    host_store.upsert_on_connect(
        host_id="f54bb9272002938a3a934bfcb6bb228a",
        name="alice-laptop",
        user_id="alice@example.com",
    )

    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/v1/hosts/f54bb9272002938a3a934bfcb6bb228a/filesystem",
            headers={"X-Test-User": "bob@example.com"},
        )
    assert resp.status_code == 403


# ── Pagination ──────────────────────────────────────────


async def test_list_filesystem_forwards_pagination_params(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify the ``limit`` / ``after`` / ``before`` query params are
    forwarded to the host.list_dir frame.

    Capture the frame the route sent and assert its pagination
    fields match the request. Without this forwarding, the Web
    UI's "next page" / "prev page" buttons would silently always
    return the first page.
    """
    from omnigent.host.frames import HostListDirEntry

    app, registry, _comm, replies, _drain = fs_setup

    # Capture the most recent list_dir frame at the registry
    # level so the assertion sees the actual server output.
    captured: dict[str, Any] = {}
    original_send = registry.send_text

    def _capturing_send(conn: Any, text: str) -> None:
        """Wrap send_text to capture list_dir frames.

        :param conn: Host connection.
        :param text: Outbound JSON frame text.
        """
        frame = decode_host_frame(text)
        if isinstance(frame, HostListDirFrame):
            captured["limit"] = frame.limit
            captured["after"] = frame.after
            captured["before"] = frame.before
        original_send(conn, text)

    registry.send_text = _capturing_send  # type: ignore[method-assign]
    replies["/foo"] = {
        "entries": [
            HostListDirEntry(
                name="x",
                path="/foo/x",
                type="file",
                bytes=1,
                modified_at=1,
            ),
        ],
        "has_more": False,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/filesystem/foo",
            params={"limit": 5, "after": "/foo/m"},
        )
    assert resp.status_code == 200
    assert captured == {"limit": 5, "after": "/foo/m", "before": None}


async def test_list_filesystem_limit_above_max_rejected(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify ``limit`` above the configured max is rejected with 422.

    Without an upper bound, a client could request a page of
    millions of entries — the host would happily attempt the
    listing and the JSON response could exhaust memory.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/filesystem",
            params={"limit": 100_000},
        )
    # FastAPI returns 422 for failed Query validation.
    assert resp.status_code == 422


async def test_list_filesystem_windows_drive_path_is_not_posixified(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """Windows drive paths must reach the host without a leading slash.

    FastAPI strips the URL leading slash; the handler used to always
    prepend ``/``, turning ``C:/Users/me/work`` into ``/C:/Users/me/work``
    which does not exist. The picker then fell through to the drive root.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["C:/Users/alice/work"] = {
        "entries": [
            HostListDirEntry(
                name="src",
                path=r"C:\Users\alice\work\src",
                type="directory",
                bytes=None,
                modified_at=1779980000,
            ),
        ],
        "has_more": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/C:/Users/alice/work")
    assert resp.status_code == 200, resp.text
    names = [entry["name"] for entry in resp.json()["data"]]
    assert names == ["src"]
