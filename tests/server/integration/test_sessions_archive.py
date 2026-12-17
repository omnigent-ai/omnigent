"""Integration tests for session archive lifecycle and agent contents download.

Covers:
- ``PATCH /v1/sessions/{id}`` with ``archived=True/False``
- ``GET /v1/sessions`` with ``include_archived`` filtering
- ``GET /v1/sessions/{id}/agent/contents`` returning a valid gzip tarball

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
(real stores + mock LLM) so the tests hit the real route-to-store
pipeline without subprocesses.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import gzip
import io
import tarfile
import types
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.routes import _host_launch
from omnigent.server.routes import sessions as _sessions_facade
from omnigent.server.routes._sessions import common as _sessions_common
from omnigent.server.routes._sessions import orchestration as _sessions_orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_archive_stop_grace() -> object:
    """
    Fire the deferred archive teardown immediately in these tests.

    The handler defers the runner teardown past the Undo window (see
    ``_ARCHIVE_STOP_UNDO_GRACE_S``); zeroing it here keeps the stop-runs /
    stop-skipped assertions fast. Tests that need the timer to stay pending
    (to observe or cancel it) set their own grace.
    """
    with patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
        yield


# ── Archive / unarchive lifecycle ────────────────────────


async def test_session_not_archived_by_default(
    client: httpx.AsyncClient,
) -> None:
    """A freshly created session has ``archived=False``."""
    session = await create_test_session(client, name="archive-default")
    assert session["archived"] is False


async def test_archive_hides_session_from_default_listing(
    client: httpx.AsyncClient,
) -> None:
    """Archiving a session removes it from the default GET /v1/sessions listing."""
    session = await create_test_session(client, name="archive-hide")
    session_id = session["id"]

    # Archive it.
    patch_resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": True},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["archived"] is True

    # Default listing (include_archived=False) should not contain it.
    listing = await client.get("/v1/sessions")
    assert listing.status_code == 200
    listed_ids = [s["id"] for s in listing.json()["data"]]
    assert session_id not in listed_ids


async def test_archived_session_appears_with_include_archived(
    client: httpx.AsyncClient,
) -> None:
    """An archived session is returned when ``include_archived=True``."""
    session = await create_test_session(client, name="archive-include")
    session_id = session["id"]

    await client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": True},
    )

    listing = await client.get("/v1/sessions", params={"include_archived": "true"})
    assert listing.status_code == 200
    listed_ids = [s["id"] for s in listing.json()["data"]]
    assert session_id in listed_ids


async def test_unarchive_restores_session_to_default_listing(
    client: httpx.AsyncClient,
) -> None:
    """Unarchiving a session makes it visible in the default listing again."""
    session = await create_test_session(client, name="archive-restore")
    session_id = session["id"]

    # Archive then unarchive.
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    patch_resp = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": False},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["archived"] is False

    # Back in the default listing.
    listing = await client.get("/v1/sessions")
    assert listing.status_code == 200
    listed_ids = [s["id"] for s in listing.json()["data"]]
    assert session_id in listed_ids


async def test_archived_session_refuses_a_new_message(
    client: httpx.AsyncClient,
) -> None:
    """An archived session takes no new user message, as timers and peer sends don't."""
    session = await create_test_session(client, name="archive-refuses-message")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})

    sent = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    assert sent.status_code == 409, sent.text
    assert "archived" in sent.text


async def test_archived_session_refuses_a_slash_command(
    client: httpx.AsyncClient,
) -> None:
    """A skill invocation starts a turn too, so an archived session refuses it."""
    session = await create_test_session(client, name="archive-refuses-skill")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})

    sent = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "slash_command", "data": {"kind": "skill", "name": "review"}},
    )

    assert sent.status_code == 409, sent.text
    assert "archived" in sent.text


async def test_restored_session_accepts_messages_again(
    client: httpx.AsyncClient,
) -> None:
    """The refusal follows the archived flag, so unarchiving lifts it."""
    session = await create_test_session(client, name="archive-restore-message")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": False})

    sent = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )

    # Whatever the runner does with it, the archive refusal no longer applies.
    assert "archived" not in sent.text


async def test_each_archive_reports_its_own_session_event(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive, unarchive and archive again report two archives; a repeat reports none."""
    from omnigent.server.scheduled import session_triggers

    seen: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        session_triggers,
        "notify",
        lambda event_type, session_id, occurrence=None, **_: seen.append(
            (event_type, session_id, occurrence)
        ),
    )
    session = await create_test_session(client, name="archive-twice")
    session_id = session["id"]
    for archived in (True, True, False, True):
        response = await client.patch(f"/v1/sessions/{session_id}", json={"archived": archived})
        assert response.status_code == 200, response.text
    archives = [event for event in seen if event[0] == "session.archived"]
    assert archives == [("session.archived", session_id, None)] * 2


# ── Best-effort stop before archive ───────────────────────


async def _drain_detached_stops() -> None:
    """
    Wait out the archive PATCH's detached best-effort stop.

    The handler spawns the stop as a retained background task and responds
    immediately, so assertions about the stop must let it finish first.
    """
    await asyncio.gather(
        *list(_sessions_orchestration._detached_stop_tasks),
        return_exceptions=True,
    )


async def test_archive_running_session_attempts_stop(
    client: httpx.AsyncClient,
) -> None:
    """Archiving a running session calls ``_stop_session_via_runner``."""
    session = await create_test_session(client, name="archive-running")
    session_id = session["id"]

    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True},
            )
            await _drain_detached_stops()
        assert resp.status_code == 200
        assert resp.json()["archived"] is True
        mock_stop.assert_awaited_once()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_does_not_block_on_slow_stop(
    client: httpx.AsyncClient,
) -> None:
    """
    The PATCH responds while the best-effort stop is still in flight.

    The stop carries per-runner timeouts of several seconds against a
    wedged or asleep runner; awaiting it inline made every archive of a
    running session eat those timeouts before the flag flipped. The
    handler detaches the stop instead — the response must not wait for
    it, and the stop must still run.
    """
    session = await create_test_session(client, name="archive-slow-stop")
    session_id = session["id"]

    release = asyncio.Event()
    stop_entered = asyncio.Event()
    stopped: list[str] = []

    async def _parked_stop(sid: str, *_args: object) -> None:
        stopped.append(sid)
        stop_entered.set()
        await release.wait()

    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_facade, "_best_effort_stop", _parked_stop):
            # Would exhaust the timeout here if the handler awaited the
            # stop inline (the fake stop parks until released below).
            resp = await asyncio.wait_for(
                client.patch(f"/v1/sessions/{session_id}", json={"archived": True}),
                timeout=5.0,
            )
            assert resp.status_code == 200
            assert resp.json()["archived"] is True
            # The detached stop re-reads the row in a thread before it parks
            # on the release gate. Wait for it to reach the gate.
            await asyncio.wait_for(stop_entered.wait(), timeout=5.0)
            assert stopped == [session_id]
            release.set()
            await _drain_detached_stops()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_idle_parent_stops_running_child(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Archiving an idle parent with a running child stops the child.

    Regression test: ``_best_effort_stop`` previously used the child
    rollup only to decide whether to act, then always issued the stop
    against the parent's own session id. A parent that has already gone
    idle while its sub-agent child keeps running would get a no-op stop,
    leaving the child orphaned once the parent (and its DB row, via the
    cascading subtree delete/archive) is gone.
    """
    session = await create_test_session(client, name="archive-idle-parent-child")
    session_id = session["id"]

    conv_store = SqlAlchemyConversationStore(db_uri)
    child = conv_store.create_conversation(
        kind="sub_agent",
        title="researcher:auth",
        parent_conversation_id=session_id,
        agent_id=session["agent_id"],
    )

    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[child.id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True},
            )
            await _drain_detached_stops()
        assert resp.status_code == 200
        assert resp.json()["archived"] is True
        # The child must be the one stopped, not the (idle) parent.
        mock_stop.assert_awaited_once()
        assert mock_stop.await_args is not None
        assert mock_stop.await_args.args[0] == child.id
    finally:
        _sessions_common._session_status_cache.pop(child.id, None)


@pytest.mark.parametrize("cleanup_status", [200, 503, "stalled-headers", "stalled-body"])
async def test_archive_tears_down_host_spawned_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    cleanup_status: int | str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Archiving a host-spawned session tears down its dedicated runner.

    Killing the pane alone leaves the host-launched runner connected, so
    ``/health`` keeps reporting ``runner_online: true`` and a later
    message hangs on "working" against a dead pane. Archive is the one
    lifecycle action with no client-side stop, so the server carries the
    teardown itself rather than racing a second stop against the same
    runner.
    """
    session = await create_test_session(client, name="archive-host-spawned")
    session_id = session["id"]

    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.set_host_id(
        session_id, "a1b2c3d4e5f61234567890abcdef0123", workspace="/tmp/archive-ws"
    )
    conv_store.set_runner_id(session_id, "b1b2c3d4e5f61234567890abcdef0123")

    mock_teardown = AsyncMock(return_value=True)
    requests: list[httpx.Request] = []
    canceled = asyncio.Event()

    async def stall() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()

    class StalledBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await stall()
            yield b""

    async def handle_cleanup(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if cleanup_status == "stalled-headers":
            await stall()
        if cleanup_status == "stalled-body":
            return httpx.Response(200, stream=StalledBody())
        return httpx.Response(int(cleanup_status))

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle_cleanup), base_url="http://runner"
    )
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with (
            patch.object(_sessions_orchestration, "_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S", 0.05),
            patch.object(
                _sessions_orchestration, "_stop_session_via_runner", AsyncMock(return_value=True)
            ),
            patch.object(_sessions_facade, "_stop_session_host_runner", mock_teardown),
            patch.object(
                _sessions_facade, "_get_runner_client", AsyncMock(return_value=runner_client)
            ),
        ):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True},
            )
            await asyncio.wait_for(_drain_detached_stops(), timeout=5.0)
        assert resp.status_code == 200
        assert resp.json()["archived"] is True
        assert [(request.method, request.url.path) for request in requests] == [
            ("DELETE", f"/v1/sessions/{session_id}")
        ]
        failures = [
            record
            for record in caplog.records
            if "Archive runner-session teardown failed" in record.message
        ]
        if isinstance(cleanup_status, str):
            assert canceled.is_set()
            assert len(failures) == 1
            assert failures[0].exc_info is not None
            assert isinstance(failures[0].exc_info[1], TimeoutError)
        elif cleanup_status == 503:
            assert len(failures) == 1
        else:
            assert not failures
        mock_teardown.assert_awaited_once()
        assert mock_teardown.await_args is not None
        assert mock_teardown.await_args.args[:3] == (
            session_id,
            "a1b2c3d4e5f61234567890abcdef0123",
            "b1b2c3d4e5f61234567890abcdef0123",
        )
    finally:
        await runner_client.aclose()
        _sessions_common._session_status_cache.pop(session_id, None)
        _sessions_common._intentional_stop_sessions.pop(session_id, None)


_SHARDED_HOST_ID = "c1b2c3d4e5f61234567890abcdef0123"


@pytest.mark.parametrize(
    ("target", "host_state", "status"),
    [
        *(
            (target, host_state, status)
            for target in ("host_bound", "inherited_host")
            for host_state, status in (
                ("on_other_replica", 400),
                ("on_this_replica", 200),
                ("offline", 200),
            )
        ),
        ("rebound_child", "on_other_replica", 200),
    ],
)
async def test_sharded_archive_requires_the_host_replica(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    host_state: str,
    status: int,
) -> None:
    """
    A sharded archive commits only on the replica that can stop the runner.

    The teardown reaches the host-launched runner over the host's tunnel. On a
    replica without it, committing ``archived`` would hide a session whose
    runner keeps running, so a live host elsewhere gets ``wrong_replica``
    naming the host's slice key, and the session is untouched. A sub-agent
    with no host of its own runs on its parent's, so it is routed the same way,
    unless it was rebound to another runner. An offline host has no runner to
    stop, so its archive still succeeds.
    """
    session = await create_test_session(client, name=f"archive-sharded-{host_state}-{target}")
    parent_id = session["id"]
    runner_id = "d1b2c3d4e5f61234567890abcdef0123"
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.set_host_id(parent_id, _SHARDED_HOST_ID, workspace="/tmp/archive-ws")
    conv_store.set_runner_id(parent_id, runner_id)
    session_id = parent_id
    if target != "host_bound":
        parent = conv_store.get_conversation(parent_id)
        assert parent is not None
        child = conv_store.create_conversation(
            kind="sub_agent",
            title="worker",
            parent_conversation_id=parent_id,
            agent_id=parent.agent_id,
            runner_id=runner_id
            if target == "inherited_host"
            else "e1b2c3d4e5f61234567890abcdef0123",
            sub_agent_name="worker",
        )
        assert child.host_id is None
        session_id = child.id
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(_SHARDED_HOST_ID, "archive-host", "local")
    if host_state == "offline":
        host_store.set_offline(_SHARDED_HOST_ID)
    monkeypatch.setattr(app.state, "host_store", host_store)
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    tunnel = types.SimpleNamespace(hello=types.SimpleNamespace(version="test"))
    local_tunnel = (
        patch.object(app.state.host_registry, "get", lambda _host_id: tunnel)
        if host_state == "on_this_replica"
        else contextlib.nullcontext()
    )

    mock_teardown = AsyncMock(return_value=True)
    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with (
            local_tunnel,
            patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop),
            patch.object(_sessions_facade, "_stop_session_host_runner", mock_teardown),
        ):
            resp = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
            await _drain_detached_stops()
        assert resp.status_code == status, resp.text
        archived = (await client.get(f"/v1/sessions/{session_id}")).json()["archived"]
        if status == 400:
            error = resp.json()["error"]
            assert error["code"] == "wrong_replica"
            assert error["slice_key"] == _SHARDED_HOST_ID
            assert archived is False
            mock_stop.assert_not_awaited()
            mock_teardown.assert_not_awaited()
        else:
            assert archived is True
            assert session_id in [call.args[0] for call in mock_stop.await_args_list]
        if target != "host_bound":
            # Archiving the sub-agent leaves its parent and the parent's runner alone.
            assert (await client.get(f"/v1/sessions/{parent_id}")).json()["archived"] is False
            mock_teardown.assert_not_awaited()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)
        _sessions_common._intentional_stop_sessions.pop(session_id, None)


async def test_failed_archive_leaves_session_running(
    client: httpx.AsyncClient,
) -> None:
    """
    A rejected archive PATCH must not stop the session.

    The stop is spawned only after the archived flag commits, so a
    request that fails a later validation (here a server-derived
    per-user pin key) leaves the session both unarchived and untouched.
    """
    session = await create_test_session(client, name="archive-rejected")
    session_id = session["id"]

    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True, "labels": {"omnigent.pinned.someone": "1"}},
            )
            await _drain_detached_stops()
        assert resp.status_code >= 400
        mock_stop.assert_not_awaited()
        listed = await client.get(f"/v1/sessions/{session_id}")
        assert listed.json()["archived"] is False
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_proceeds_when_stop_fails(
    client: httpx.AsyncClient,
) -> None:
    """Archive succeeds even when the runner stop raises."""
    session = await create_test_session(client, name="archive-stop-fail")
    session_id = session["id"]

    mock_stop = AsyncMock(side_effect=ConnectionError("runner gone"))
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": True},
            )
            await _drain_detached_stops()
        assert resp.status_code == 200
        assert resp.json()["archived"] is True
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_proceeds_when_child_lookup_fails(
    client: httpx.AsyncClient,
) -> None:
    """Archive succeeds even when the child-id DB lookup raises."""
    session = await create_test_session(client, name="archive-db-fail")
    session_id = session["id"]

    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(
            _sessions_orchestration,
            "_best_effort_stop",
            wraps=_sessions_orchestration._best_effort_stop,
        ):
            orig = _sessions_orchestration._best_effort_stop

            async def _patched_stop(sid, cs, rr):
                with patch.object(
                    cs,
                    "list_child_conversation_ids_by_parent",
                    side_effect=RuntimeError("transient DB error"),
                ):
                    await orig(sid, cs, rr)

            with patch.object(_sessions_facade, "_best_effort_stop", _patched_stop):
                resp = await client.patch(
                    f"/v1/sessions/{session_id}",
                    json={"archived": True},
                )
                await _drain_detached_stops()
        assert resp.status_code == 200
        assert resp.json()["archived"] is True
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_idle_session(
    client: httpx.AsyncClient,
) -> None:
    """An idle session can be archived normally (no stop needed)."""
    session = await create_test_session(client, name="archive-idle")
    session_id = session["id"]

    mock_stop = AsyncMock()
    with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"archived": True},
        )
        await _drain_detached_stops()
    assert resp.status_code == 200
    assert resp.json()["archived"] is True
    mock_stop.assert_not_awaited()


async def test_unarchive_skips_stop(
    client: httpx.AsyncClient,
) -> None:
    """Unarchiving does not attempt a stop, even if the session is running."""
    session = await create_test_session(client, name="unarchive-running")
    session_id = session["id"]

    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    # Finish setup's detached stop before observing the unarchive operation.
    await _drain_detached_stops()

    mock_stop = AsyncMock()
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            resp = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"archived": False},
            )
        assert resp.status_code == 200
        assert resp.json()["archived"] is False
        mock_stop.assert_not_awaited()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_undo_within_grace_keeps_runner_alive(
    client: httpx.AsyncClient,
) -> None:
    """
    Unarchiving before the deferred stop fires keeps the runner alive.

    Same-replica fast path: an Undo (which re-PATCHes ``archived=false``)
    cancels the pending stop, so it never runs.
    """
    session = await create_test_session(client, name="archive-undo-keep")
    session_id = session["id"]

    mock_stop = AsyncMock(return_value=True)
    resolve_runner = AsyncMock()
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with (
            patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 30.0),
            patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop),
            patch.object(_sessions_facade, "_get_runner_client", resolve_runner),
        ):
            await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
            assert session_id in _sessions_orchestration._pending_archive_stops
            undo = await client.patch(f"/v1/sessions/{session_id}", json={"archived": False})
            assert undo.json()["archived"] is False
            # The pending stop is cancelled and drops out of the registry.
            assert session_id not in _sessions_orchestration._pending_archive_stops
            await _drain_detached_stops()
        mock_stop.assert_not_awaited()
        resolve_runner.assert_not_awaited()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_stop_skips_when_row_unarchived(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    The deferred stop re-reads the store and skips a no-longer-archived row.

    Cross-replica backstop: a timer on another replica than the Undo can't
    be cancelled in memory, so firing ``_archive_stop`` against a row that
    is no longer archived must tear down nothing. Reading the persisted
    flag (not a per-replica entry) is what makes it safe.
    """
    session = await create_test_session(client, name="archive-stop-unarchived")
    session_id = session["id"]

    # Archive, then unarchive so the persisted flag reads false.
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": False})

    conv_store = SqlAlchemyConversationStore(db_uri)
    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop):
            # Simulate the deferred stop firing after the grace elapsed.
            await _sessions_orchestration._archive_stop(
                session_id, conv_store, runner_router=None, host_registry=None
            )
        mock_stop.assert_not_awaited()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_stop_retries_transient_read_then_honors_undo(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A transient read failure is retried, then the confirmed flag is honored.

    Neither guessing stop nor guessing skip on a failed read is safe. So the
    teardown retries the row read; here the retry succeeds and sees the
    session was unarchived (a late Undo persisted on ``another replica``),
    so it must NOT stop the runner.
    """
    session = await create_test_session(client, name="archive-stop-retry-undo")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    # Persist the Undo, as another replica would.
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": False})

    conv_store = SqlAlchemyConversationStore(db_uri)
    real_get = conv_store.get_conversation
    calls = {"n": 0}

    def _flaky_once(sid: str) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient store failure")
        return real_get(sid)

    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"
    try:
        with (
            patch.object(conv_store, "get_conversation", _flaky_once),
            patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop),
        ):
            await _sessions_orchestration._archive_stop(
                session_id, conv_store, runner_router=None, host_registry=None
            )
        assert calls["n"] >= 2  # retried past the transient failure
        mock_stop.assert_not_awaited()  # confirmed unarchive → left alone
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_archive_stop_skips_when_read_never_succeeds(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A sustained read outage gives up and skips, never blindly stopping.

    If every retry fails we can't confirm the archived state, so the
    conservative choice is to leave the runner (a later lifecycle event
    reaps it) rather than risk killing a session that was just unarchived.
    """
    session = await create_test_session(client, name="archive-stop-read-outage")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    # Finish setup's scheduled stop before injecting the read outage.
    await _drain_detached_stops()

    conv_store = SqlAlchemyConversationStore(db_uri)
    mock_stop = AsyncMock(return_value=True)
    _sessions_common._session_status_cache[session_id] = "running"

    def _always_raise(*_a: object, **_k: object) -> None:
        raise RuntimeError("sustained store outage")

    try:
        with (
            patch.object(_sessions_orchestration, "_ARCHIVE_STOP_LOOKUP_RETRY_S", 0.0),
            patch.object(conv_store, "get_conversation", _always_raise),
            patch.object(_sessions_orchestration, "_stop_session_via_runner", mock_stop),
        ):
            await _sessions_orchestration._archive_stop(
                session_id, conv_store, runner_router=None, host_registry=None
            )
        mock_stop.assert_not_awaited()  # gave up, did not blind-stop
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_cancel_cannot_interrupt_teardown_in_flight(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A cancel racing an in-flight teardown can't strand the intentional-stop
    marker.

    Once ``_archive_stop`` passes its archived-flag guard it unregisters
    from the pending map, so a late ``_cancel_pending_archive_stop`` (an
    Undo racing the teardown) is a no-op and the stop runs to completion —
    the marker it sets is only cleared by the stop's own logic, never left
    dangling by a cancellation mid-await.
    """
    session = await create_test_session(client, name="archive-cancel-race")
    session_id = session["id"]
    conv_store = SqlAlchemyConversationStore(db_uri)
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _parked_best_effort(*_args: object, **_kwargs: object) -> None:
        entered.set()
        await release.wait()

    _sessions_common._session_status_cache[session_id] = "running"
    try:
        # Drive the REAL registered path: _spawn_archive_stop registers a task
        # in _pending_archive_stops (grace=0 so it starts at once), and the
        # parked best-effort stop holds it at the in-flight point.
        with (
            patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0),
            patch.object(_sessions_facade, "_best_effort_stop", _parked_best_effort),
        ):
            _sessions_orchestration._spawn_archive_stop(session_id, conv_store, None, None)
            registered = _sessions_orchestration._pending_archive_stops.get(session_id)
            assert registered is not None
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            # The registered task is now mid-teardown; it must have removed
            # ITSELF from the map, so a cancel here can't reach and interrupt it.
            assert session_id not in _sessions_orchestration._pending_archive_stops
            _sessions_orchestration._cancel_pending_archive_stop(session_id)
            release.set()
            await asyncio.wait_for(registered, timeout=5.0)
            # The very task the map held ran to completion, not cancelled.
            assert not registered.cancelled()
    finally:
        _sessions_common._session_status_cache.pop(session_id, None)


async def test_delete_worktree_requires_archive(
    client: httpx.AsyncClient,
) -> None:
    """``delete_worktree`` without ``archived=true`` is rejected."""
    session = await create_test_session(client, name="archive-worktree-invalid")
    resp = await client.patch(
        f"/v1/sessions/{session['id']}",
        json={"title": "x", "delete_worktree": True},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("delete_worktree", [True, False])
async def test_archive_stop_removes_worktree_when_requested(
    client: httpx.AsyncClient,
    db_uri: str,
    delete_worktree: bool,
) -> None:
    """The archive teardown removes the worktree (keeping the branch) only on opt-in."""
    session = await create_test_session(client, name=f"archive-worktree-{delete_worktree}")
    session_id = session["id"]
    await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})

    conv_store = SqlAlchemyConversationStore(db_uri)
    real_conv = conv_store.get_conversation(session_id)
    assert real_conv is not None
    worktree_conv = dataclasses.replace(
        real_conv,
        git_branch="feature/x",
        workspace="/repo-worktrees/feature-x",
        host_id="host_1",
        runner_id=None,
    )
    mock_remove = AsyncMock()
    with (
        patch.object(conv_store, "get_conversation", return_value=worktree_conv),
        patch.object(_sessions_facade, "_best_effort_stop", AsyncMock()),
        patch.object(_sessions_facade, "_remove_session_worktree_best_effort", mock_remove),
    ):
        await _sessions_orchestration._archive_stop(
            session_id,
            conv_store,
            runner_router=None,
            host_registry=None,
            delete_worktree=delete_worktree,
        )
    if not delete_worktree:
        mock_remove.assert_not_awaited()
        return
    mock_remove.assert_awaited_once()
    kwargs = mock_remove.await_args.kwargs
    assert kwargs["worktree_path"] == "/repo-worktrees/feature-x"
    assert kwargs["branch"] == "feature/x"
    assert kwargs["delete_branch"] is False
    assert kwargs["exclude_conversation_id"] == session_id


# ── Agent contents download ──────────────────────────────


async def test_agent_contents_returns_valid_gzip_tarball(
    client: httpx.AsyncClient,
) -> None:
    """GET /v1/sessions/{id}/agent/contents returns a valid tar.gz bundle."""
    session = await create_test_session(client, name="contents-download")
    session_id = session["id"]

    resp = await client.get(f"/v1/sessions/{session_id}/agent/contents")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/gzip"

    # Verify the bytes are valid gzip.
    decompressed = gzip.decompress(resp.content)
    assert len(decompressed) > 0

    # Verify the bytes are a valid tar archive containing config.yaml.
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        names = tf.getnames()
        assert "config.yaml" in names


async def test_agent_contents_404_for_nonexistent_session(
    client: httpx.AsyncClient,
) -> None:
    """GET /v1/sessions/{id}/agent/contents returns 404 for a missing session."""
    resp = await client.get("/v1/sessions/conv_nonexistent/agent/contents")
    assert resp.status_code == 404


async def test_archive_passes_the_servers_sandbox_config_to_the_teardown(
    app, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive teardown gets the deployment config that decides a sandbox stop."""
    session = await create_test_session(client, name="archive-sandbox-stop")
    sandbox_config, host_store = object(), object()
    monkeypatch.setattr(app.state, "sandbox_config", sandbox_config, raising=False)
    monkeypatch.setattr(app.state, "host_store", host_store, raising=False)
    stop_sandbox = AsyncMock(return_value=False)
    with patch.object(_sessions_orchestration, "stop_archived_session_sandbox", stop_sandbox):
        resp = await client.patch(f"/v1/sessions/{session['id']}", json={"archived": True})
        await _drain_detached_stops()
    assert resp.status_code == 200, resp.text
    (call,) = stop_sandbox.await_args_list
    conv, passed_host_store, _conversations, passed_config = call.args
    assert conv.id == session["id"] and conv.archived is True
    assert passed_host_store is host_store and passed_config is sandbox_config
