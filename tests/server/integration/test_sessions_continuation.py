"""Integration tests shared by claude-sdk ``/clear`` and ``/rewind``.

Both continue a session in a new one on the same placement through one server
path. These scenarios hold for either command; each command's own suite keeps
its happy path and command-specific refusals.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import CAP_MCP_REGISTRY, HostHelloFrame
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, MCP_SELECTION_PREFIX
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_events
from omnigent.server.schemas import SessionEventInput
from omnigent.server.sharing_settings import DefaultPublicSessions
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.tools.browser_agent_tools import BROWSER_AGENT_TOOLS_LABEL
from tests._helpers.conversation_store import RequestScopedStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import all_session_ids, register_test_runner
from tests.server.integration._session_continuation import (
    _COMPACT_INPUT,
    _HOST_ID,
    _MESSAGE_INPUT,
    _OWNER,
    _READER,
    _RUNNER_ID,
    _SKILL_INPUT,
    _STRANGER,
    LiveRunner,
    bind_to_host,
    continue_session,
    create_placed_session,
    install_live_runner,
    install_managed_sandbox,
    message_texts,
    resolve_harness_as,
    save_inference_snapshot,
)
from tests.server.integration._session_continuation import (
    auth_live_runner as auth_live_runner,
)
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)

pytestmark = pytest.mark.asyncio

COMMANDS = ["clear", "rewind"]


@pytest.mark.parametrize(
    ("deleted_first", "survivor_archived"),
    [
        pytest.param("original", False, id="original"),
        pytest.param("continuation", False, id="continuation"),
        pytest.param("original", True, id="original-archived-survivor"),
    ],
)
@pytest.mark.parametrize("command", COMMANDS)
async def test_deleting_one_side_keeps_their_shared_sandbox(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    deleted_first: str,
    survivor_archived: bool,
) -> None:
    """Both sessions work in one managed sandbox.

    Deleting either leaves the other bound to the host and the sandbox
    running, even when the survivor is archived; deleting the last one still
    tears the sandbox down.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    host_store, launcher = install_managed_sandbox(app, db_uri, monkeypatch, f"sb-{command}")
    source_id = await create_placed_session(client, store)
    continued = await continue_session(client, store, source_id, command)
    assert continued.is_success, continued.text
    new_id = continued.json()["session_id"]
    first, last = (source_id, new_id) if deleted_first == "original" else (new_id, source_id)
    if survivor_archived:
        monkeypatch.setattr(sessions_module, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
        archived = await client.patch(f"/v1/sessions/{last}", json={"archived": True})
        assert archived.status_code == 200, archived.text
        await asyncio.gather(*list(orchestration._detached_stop_tasks), return_exceptions=True)

    deleted = await client.delete(f"/v1/sessions/{first}")

    assert deleted.status_code == 200, deleted.text
    survivor = store.get_conversation(last)
    assert survivor is not None and survivor.host_id == _HOST_ID
    assert host_store.get_host(_HOST_ID) is not None
    assert launcher.terminated == []

    deleted = await client.delete(f"/v1/sessions/{last}")

    assert deleted.status_code == 200, deleted.text
    assert launcher.terminated == [f"sb-{command}"]
    assert host_store.get_host(_HOST_ID) is None


@dataclass
class Handoff:
    """The app and client a continuation runs on, with a live runner installed."""

    app: FastAPI
    client: httpx.AsyncClient
    owner: str | None


@pytest.fixture
def handoff(request: pytest.FixtureRequest) -> Handoff:
    """Signed in as ``request.param`` on the app with permissions, else the shared app.

    A sync fixture, so it can pick the async app fixtures before the test's loop runs.
    """
    owner: str | None = getattr(request, "param", None)
    prefix = "auth_" if owner is not None else ""
    client: httpx.AsyncClient = request.getfixturevalue(f"{prefix}client")
    request.getfixturevalue(f"{prefix}live_runner")
    if owner is not None:
        client.headers["X-Forwarded-Email"] = owner
    return Handoff(app=request.getfixturevalue(f"{prefix}app"), client=client, owner=owner)


@pytest.mark.parametrize(
    ("deleted", "handoff"),
    [
        ("before_fork", None),
        ("after_fork", None),
        # Signed in with the runner offline: nothing but the copied sharing
        # gives the owner the continuation, and the deleted original has none.
        ("after_fork", _OWNER),
        ("after_fork_then_failure", None),
        ("not_then_failure", None),
    ],
    indirect=["handoff"],
)
@pytest.mark.parametrize("command", COMMANDS)
async def test_deleting_the_original_during_the_handoff_never_strands_the_continuation(
    handoff: Handoff,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    deleted: str,
) -> None:
    """A delete of the original racing the command never leaves a sandbox-less continuation.

    Once the continuation exists it already holds the host, so the delete keeps
    the sandbox; a delete that lands first leaves no continuation behind. If
    the continuation then fails to be placed, or no one would own it, removing
    it releases the sandbox it was the last user of, but not one the original
    still uses.
    """
    app, client, owner = handoff.app, handoff.client, handoff.owner
    signed_in = owner is not None
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    host_store, launcher = install_managed_sandbox(app, db_uri, monkeypatch, f"sb-{command}")
    source_id = await create_placed_session(
        client, store, runner_id=None if signed_in else _RUNNER_ID, user=owner
    )
    before = len((await client.get("/v1/sessions")).json()["data"])
    if deleted.endswith("then_failure"):
        resolve_runner = sessions_module._get_runner_client

        async def reject_the_continuation(session_id: str, *args: Any, **kwargs: Any) -> Any:
            if session_id != source_id:
                raise OmnigentError(
                    "the runner rejected the new session", code=ErrorCode.RUNNER_UNAVAILABLE
                )
            return await resolve_runner(session_id, *args, **kwargs)

        monkeypatch.setattr(sessions_module, "_get_runner_client", reject_the_continuation)
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    fork = SqlAlchemyConversationStore.fork_conversation

    def fork_around_the_delete(self: Any, *args: Any, **kwargs: Any) -> Any:
        forked = fork(self, *args, **kwargs) if deleted != "before_fork" else None
        loop.call_soon_threadsafe(paused.set)
        assert resume.wait(timeout=budget(10))
        return forked if forked is not None else fork(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "fork_conversation", fork_around_the_delete)
    continuing = asyncio.create_task(continue_session(client, store, source_id, command))
    await asyncio.wait_for(paused.wait(), timeout=budget(10))
    if deleted != "not_then_failure":
        removed = await client.delete(f"/v1/sessions/{source_id}")
        assert removed.status_code == 200, removed.text
    resume.set()
    continued = await asyncio.wait_for(continuing, timeout=budget(10))

    if deleted == "not_then_failure":
        # The original still uses the sandbox, so only the continuation goes.
        assert continued.status_code >= 400, continued.text
        assert len((await client.get("/v1/sessions")).json()["data"]) == before
        original = store.get_conversation(source_id)
        assert original is not None and original.host_id == _HOST_ID
        assert host_store.get_host(_HOST_ID) is not None
        assert launcher.terminated == []
        return
    if deleted != "after_fork" or signed_in:
        # No session is left on the sandbox, so it is torn down.
        assert continued.status_code >= 400, continued.text
        assert len((await client.get("/v1/sessions")).json()["data"]) == before - 1
        assert launcher.terminated == [f"sb-{command}"]
        assert host_store.get_host(_HOST_ID) is None
        return
    assert continued.is_success, continued.text
    continuation = store.get_conversation(continued.json()["session_id"])
    assert continuation is not None and continuation.host_id == _HOST_ID
    assert host_store.get_host(_HOST_ID) is not None
    assert launcher.terminated == []


@pytest.mark.parametrize("command", COMMANDS)
async def test_refuses_input_sent_while_it_moves_the_session(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """A message, skill, ``/compact`` or repeated command sent mid-move is refused.

    Another tab acts while the move is under way: during ``/clear``'s release,
    or while the runner sets the rewound session up (``/rewind`` frees no
    client). The message, skill or compact (an SDK compact runs a turn) would
    otherwise run in the original chat while viewers follow the new one, and
    the repeated command would fork again. The first command still completes,
    and the guard ends with it.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store)
    turns_sent: list[httpx.Response] = []
    repeated: list[httpx.Response] = []

    async def act_from_another_tab() -> None:
        # Only the first move acts; an unguarded repeat must not recurse.
        live_runner.on_clear = live_runner.on_session_init = None
        repeated.append(await continue_session(client, store, source_id, command))
        for turn_input in (_MESSAGE_INPUT, _SKILL_INPUT, _COMPACT_INPUT):
            turns_sent.append(
                await client.post(f"/v1/sessions/{source_id}/events", json=turn_input)
            )

    if command == "clear":
        live_runner.on_clear = act_from_another_tab
    else:
        live_runner.on_session_init = act_from_another_tab
    before = len((await client.get("/v1/sessions")).json()["data"])

    resp = await continue_session(client, store, source_id, command)

    assert resp.is_success, resp.text
    new_id = resp.json()["session_id"]
    assert [r.status_code for r in turns_sent] == [409, 409, 409], [r.text for r in turns_sent]
    assert all("moving to a new session" in r.text for r in turns_sent)
    assert [body for _path, body in live_runner.posts if body.get("type") == "compact"] == []
    assert [r.status_code for r in repeated] == [409], repeated[0].text
    assert "already moving" in repeated[0].text
    # Only the first command released a client or made a session.
    assert len([b for _path, b in live_runner.posts if b.get("type") == "clear"]) == (
        1 if command == "clear" else 0
    )
    assert len((await client.get("/v1/sessions")).json()["data"]) == before + 1
    assert not orchestration._session_is_moving(source_id)
    assert [body for _path, body in live_runner.posts if body.get("type") == "message"] == []
    assert "Q3" not in message_texts(store, source_id)
    assert live_runner.superseded == [(source_id, new_id, command)]
    # The guard ends with the move: the original chat takes messages again.
    resumed = await client.post(
        f"/v1/sessions/{source_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Q4"}]},
        },
    )
    assert resumed.status_code < 300, resumed.text
    compacted = await client.post(f"/v1/sessions/{source_id}/events", json=_COMPACT_INPUT)
    assert compacted.status_code < 300, compacted.text
    assert [body for _path, body in live_runner.posts if body.get("type") == "compact"] == [
        {"type": "compact"}
    ]
    assert not orchestration._session_is_starting(source_id)


@pytest.mark.parametrize("failure", ["after_setup", "unconfirmed_initialization"])
@pytest.mark.parametrize("command", COMMANDS)
async def test_a_continuation_that_fails_once_sent_to_the_runner_leaves_nothing_behind(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    failure: str,
) -> None:
    """A continuation failing once sent to the runner leaves nothing behind.

    Either detaching the original fails after the runner set the new session
    up, or the runner never confirms the saved inference configuration it must
    accept, though it may have set the session up. The new session is deleted
    and dropped from the runner, was never listed in the owner's tabs, and the
    original keeps its history with no notice or redirect.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store)
    if failure == "after_setup":
        monkeypatch.setattr(
            SqlAlchemyConversationStore,
            "clear_runner_id",
            Mock(side_effect=OmnigentError("detach failed", code=ErrorCode.INTERNAL_ERROR)),
        )
    else:
        save_inference_snapshot(
            db_uri,
            source_id,
            {"runtime_config": {}, "harness": "claude-sdk", "owner_id": "local"},
        )
    before = len((await client.get("/v1/sessions")).json()["data"])

    resp = await continue_session(client, store, source_id, command)

    if failure == "after_setup":
        assert resp.status_code == 500, resp.text
    else:
        assert resp.status_code == 503, resp.text
        assert "did not accept this session's saved inference configuration" in resp.text
    initialized = [
        body["session_id"] for path, body in live_runner.posts if path == "/v1/sessions"
    ]
    [new_id] = [session_id for session_id in initialized if session_id != source_id]
    assert store.get_conversation(new_id) is None
    assert (f"/v1/sessions/{new_id}", {}) in live_runner.posts
    assert new_id not in live_runner.announced
    assert len((await client.get("/v1/sessions")).json()["data"]) == before
    assert message_texts(store, source_id) == ["Q1", "A1", "Q2", "A2"]
    assert live_runner.superseded == []


@pytest_asyncio.fixture
async def request_scoped_app(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[RequestScopedStore, httpx.AsyncClient, LiveRunner]]:
    """An app whose conversation store reads only with a request's state, and a live runner."""
    store = RequestScopedStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )
    async with (
        install_live_runner(app, monkeypatch) as runner,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield store, client, runner


@pytest.mark.parametrize("cancelled_during", ["fork", "runner_binding"])
@pytest.mark.parametrize("command", COMMANDS)
async def test_a_cancelled_request_still_finishes_the_move(
    request_scoped_app: tuple[RequestScopedStore, httpx.AsyncClient, LiveRunner],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    cancelled_during: str,
) -> None:
    """Cancelling the request (e.g. a client disconnect) mid-move leaves no half-made session.

    Once allowed, the move runs to its end on its own: exactly one new session
    is placed and announced, a retry is refused while it runs, and the original
    is superseded but can still be resumed. The move keeps the state of the
    request that started it, so it still reads after that request has ended.
    """
    store, client, live_runner = request_scoped_app
    resolve_harness_as(monkeypatch, "claude-sdk")
    source_id = await create_placed_session(client, store)
    before = len((await client.get("/v1/sessions")).json()["data"])
    loop = asyncio.get_running_loop()
    paused, resume = asyncio.Event(), threading.Event()
    if cancelled_during == "fork":
        fork = SqlAlchemyConversationStore.fork_conversation

        def fork_after_cancel(self: Any, *args: Any, **kwargs: Any) -> Any:
            loop.call_soon_threadsafe(paused.set)
            assert resume.wait(timeout=budget(10))
            return fork(self, *args, **kwargs)

        monkeypatch.setattr(SqlAlchemyConversationStore, "fork_conversation", fork_after_cancel)
    else:
        resolve_runner = sessions_module._get_runner_client

        async def bind_after_cancel(session_id: str, *args: Any, **kwargs: Any) -> Any:
            if session_id != source_id and not paused.is_set():
                paused.set()
                await asyncio.to_thread(resume.wait, budget(10))
            return await resolve_runner(session_id, *args, **kwargs)

        monkeypatch.setattr(sessions_module, "_get_runner_client", bind_after_cancel)

    async def continue_in_a_request() -> httpx.Response:
        with store.request():
            return await continue_session(client, store, source_id, command)

    moving = asyncio.create_task(continue_in_a_request())
    await asyncio.wait_for(paused.wait(), timeout=budget(10))

    moving.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await moving
    retried = await continue_session(client, store, source_id, command)
    resume.set()
    await poll_until_async(lambda: bool(live_runner.superseded), timeout_s=budget(10))

    assert retried.status_code == 409, retried.text
    [(_, new_id, _)] = live_runner.superseded
    continuation = store.get_conversation(new_id)
    assert continuation is not None
    assert (continuation.runner_id, continuation.host_id) == (_RUNNER_ID, _HOST_ID)
    assert new_id in live_runner.announced
    assert len((await client.get("/v1/sessions")).json()["data"]) == before + 1
    assert not orchestration._session_is_moving(source_id)
    resumed = await client.post(f"/v1/sessions/{source_id}/events", json=_MESSAGE_INPUT)
    assert resumed.status_code < 300, resumed.text


@pytest.mark.parametrize("host_live", [False, True], ids=["offline", "on-another-replica"])
@pytest.mark.parametrize("command", COMMANDS)
async def test_tells_an_offline_runner_from_one_on_another_replica(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    host_live: bool,
) -> None:
    """An offline runner leaves the new session on the host, which relaunches it on send.

    A runner absent here whose host is live elsewhere is on another replica, so
    the command re-addresses there before anything is created or sent.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, runner_id="runner_gone")
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(host_id=_HOST_ID, name="laptop", user_id="local")
    if not host_live:
        host_store.set_offline(_HOST_ID)
    monkeypatch.setattr(app.state, "host_store", host_store)
    before = len((await client.get("/v1/sessions")).json()["data"])
    posts_before = len(live_runner.posts)

    resp = await continue_session(client, store, source_id, command)

    if host_live:
        assert resp.status_code == 400, resp.text
        assert "wrong_replica" in resp.text
        assert len((await client.get("/v1/sessions")).json()["data"]) == before
        assert live_runner.posts[posts_before:] == []
        assert live_runner.superseded == []
        return
    assert resp.is_success, resp.text
    new_id = resp.json()["session_id"]
    fork = store.get_conversation(new_id)
    assert fork is not None
    assert (fork.runner_id, fork.host_id, fork.workspace) == (None, _HOST_ID, "/work/repo")

    # Its next message asks the original host to launch a runner in the same workspace.
    app.state.host_registry.register(
        _HOST_ID,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="laptop", runners=[]),
        owner=None,
    )
    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))
    launches: list[tuple[str, str | None, str | None]] = []

    async def launch_runner_on_host(conv: Any, *_args: Any, **_kwargs: Any) -> Any:
        launches.append((conv.id, conv.host_id, conv.workspace))
        return _HostLaunchAttempt(
            runner_id="runner_relaunched", error_code="harness_not_configured", error="stop here"
        )

    monkeypatch.setattr(sessions_module, "_launch_runner_on_host", launch_runner_on_host)
    sent = await client.post(
        f"/v1/sessions/{new_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Q3"}]},
        },
    )
    assert sent.status_code == 202, sent.text
    assert launches == [(new_id, _HOST_ID, "/work/repo")]


@pytest.mark.parametrize(
    ("left", "host"),
    [
        pytest.param("before_validation", True, id="before_validation-host-bound"),
        pytest.param("before_validation", False, id="before_validation-runner-only"),
        pytest.param("after_validation", True, id="after_validation-host-bound"),
        pytest.param("after_validation", False, id="after_validation-runner-only"),
        # Only a host tells another replica's runner apart from a gone one.
        pytest.param("to_another_replica", True, id="to_another_replica-host-bound"),
    ],
)
@pytest.mark.parametrize("command", COMMANDS)
async def test_survives_the_runner_leaving_before_it_is_bound(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    left: str,
    host: bool,
) -> None:
    """A runner that disconnects after the check leaves no half-made session.

    It leaves before the new session's runner is validated (during ``/clear``'s
    release, or while ``/rewind``, which frees no client, makes the new
    session) or just after, when binding still reports success. A host-bound
    session then continues on the host alone; otherwise the new session is
    removed, so a retry does not leave a second copy. A runner that reconnected
    to another replica is re-addressed there instead.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, host=host)

    def leave() -> None:
        app.state.tunnel_registry.deregister(_RUNNER_ID)

    if left == "after_validation":
        resolve_runner = sessions_module._get_runner_client

        async def lose_runner_at_lookup(session_id: str, *args: Any, **kwargs: Any) -> Any:
            if session_id != source_id:
                leave()
                return None
            return await resolve_runner(session_id, *args, **kwargs)

        monkeypatch.setattr(sessions_module, "_get_runner_client", lose_runner_at_lookup)
    elif command == "clear":
        live_runner.on_clear = leave
    else:
        fork_conversation = SqlAlchemyConversationStore.fork_conversation

        def fork_then_leave(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
            forked = fork_conversation(self, *args, **kwargs)
            leave()
            return forked

        monkeypatch.setattr(SqlAlchemyConversationStore, "fork_conversation", fork_then_leave)
    if left == "to_another_replica":
        host_store = HostStore(db_uri)
        host_store.upsert_on_connect(host_id=_HOST_ID, name="laptop", user_id="local")
        monkeypatch.setattr(app.state, "host_store", host_store)
    before = len((await client.get("/v1/sessions")).json()["data"])

    announced_before = list(live_runner.announced)
    resp = await continue_session(client, store, source_id, command)

    if left == "to_another_replica":
        assert resp.status_code == 400, resp.text
        assert "wrong_replica" in resp.text
    elif host:
        assert resp.is_success, resp.text
        new_id = resp.json()["session_id"]
        fork = store.get_conversation(new_id)
        assert fork is not None
        # Placed on the host alone, holding no runner that went away.
        assert (fork.runner_id, fork.host_id, fork.workspace) == (None, _HOST_ID, "/work/repo")
        assert live_runner.superseded == [(source_id, new_id, command)]
        return
    else:
        assert resp.status_code == 503, resp.text
        assert "runner is offline" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before
    assert live_runner.superseded == []
    # A continuation that was never placed was never listed in the owner's tabs.
    assert live_runner.announced == announced_before


@pytest.mark.parametrize("command", COMMANDS)
async def test_stopping_or_archiving_the_original_leaves_the_continuation_running(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """The original no longer holds the runner it shares with its continuation.

    Stopping or archiving the original ends only that chat: the runner is not
    stopped under the continuation's running turn, and the original keeps its
    host so a later message can resume it.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store)
    continued = await continue_session(client, store, source_id, command)
    assert continued.is_success, continued.text
    new_id = continued.json()["session_id"]
    monkeypatch.setitem(sessions_module._session_status_cache, new_id, "running")
    runner_stops = AsyncMock(return_value=True)
    monkeypatch.setattr(routes_events, "_stop_host_runner_intentionally", runner_stops)
    monkeypatch.setattr(orchestration, "_stop_host_runner_intentionally", runner_stops)
    monkeypatch.setattr(sessions_module, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)

    stopped = await client.post(
        f"/v1/sessions/{source_id}/events", json={"type": "stop_session", "data": {}}
    )
    archived = await client.patch(f"/v1/sessions/{source_id}", json={"archived": True})
    await asyncio.gather(*list(orchestration._detached_stop_tasks), return_exceptions=True)

    assert stopped.status_code < 300, stopped.text
    assert archived.status_code == 200, archived.text
    runner_stops.assert_not_awaited()
    continuation = store.get_conversation(new_id)
    assert continuation is not None and continuation.runner_id == _RUNNER_ID
    assert sessions_module._session_status_cache.get(new_id) == "running"
    original = store.get_conversation(source_id)
    assert original is not None
    assert (original.runner_id, original.host_id) == (None, _HOST_ID)


@pytest.mark.parametrize(
    ("placement", "status", "message"),
    [
        ("running", 400, "Stop the current turn"),
        # An input still on its way to the runner counts as a running turn,
        # even when the session shows as failed.
        ("starting", 400, "Stop the current turn"),
        ("skill_starting", 400, "Stop the current turn"),
        # A claude-sdk compact runs a turn too.
        ("compact_starting", 400, "Stop the current turn"),
        ("failed_starting", 400, "Stop the current turn"),
        ("startup_pending", 400, "Wait for this session's first message"),
        ("none", 503, "runner is offline"),
        ("sub_agent", 400, "only available in a top-level session"),
        ("side_chat", 400, "isn't available in a side chat"),
        ("moving", 409, "already moving to a new session"),
    ],
)
@pytest.mark.parametrize("command", COMMANDS)
async def test_refusals_create_no_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    auth_live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    placement: str,
    status: int,
    message: str,
) -> None:
    """A busy, unplaced, nested or already moving session refuses the command.

    A running turn, an input (or an SDK compact) still reaching the runner or
    saved for startup, no runner or host, a sub-agent or side chat, or a move
    already in progress creates, initializes and supersedes nothing, and the
    session stays open.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        auth_client,
        store,
        runner_id=None
        if placement == "none"
        else "runner_gone"
        if placement.endswith("starting")
        else _RUNNER_ID,
        host=placement != "none",
        user=_OWNER,
    )
    message_task: asyncio.Task[httpx.Response] | None = None
    release_message = asyncio.Event()
    if placement.endswith("starting"):
        # An input to the offline runner waits on runner recovery; a failed
        # session still shows "failed" while its recovery input is pending.
        if placement == "failed_starting":
            monkeypatch.setitem(sessions_module._session_status_cache, source_id, "failed")
        recovering = asyncio.Event()
        resolve_runner = sessions_module._get_runner_client

        async def recover_runner(*args: Any, **kwargs: Any) -> Any:
            if not recovering.is_set():
                recovering.set()
                await release_message.wait()
            return await resolve_runner(*args, **kwargs)

        monkeypatch.setattr(sessions_module, "_get_runner_client", recover_runner)
        message_task = asyncio.create_task(
            auth_client.post(
                f"/v1/sessions/{source_id}/events",
                json={
                    "skill_starting": _SKILL_INPUT,
                    "compact_starting": _COMPACT_INPUT,
                }.get(placement, _MESSAGE_INPUT),
                headers={"X-Forwarded-Email": _OWNER},
            )
        )
        await asyncio.wait_for(recovering.wait(), timeout=10)
    elif placement == "startup_pending":
        # A saved first message the startup service has yet to deliver.
        startup = ManagedStartupInputs(store, auth_app.state.host_registry)
        monkeypatch.setattr(auth_app.state, "startup_inputs", startup)
        await startup.enqueue(
            source_id, SessionEventInput(**_MESSAGE_INPUT), user_id=_OWNER, headers=Headers()
        )
    elif placement == "running":
        monkeypatch.setitem(sessions_module._session_status_cache, source_id, "running")
    elif placement in ("sub_agent", "side_chat"):
        source = store.get_conversation(source_id)
        assert source is not None
        if placement == "sub_agent":
            nested = store.create_conversation(
                kind="sub_agent", parent_conversation_id=source_id, agent_id=source.agent_id
            )
            bind_to_host(store, nested.id, "/work/repo")
        else:
            # A side chat rides its source's runner and has no host of its own.
            nested = store.create_conversation(
                agent_id=source.agent_id,
                labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source_id},
            )
        store.replace_runner_id(nested.id, _RUNNER_ID)
        SqlAlchemyPermissionStore(db_uri).grant(_OWNER, nested.id, LEVEL_OWNER)
        # /rewind checks its prompt before the session.
        store.append(
            nested.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_nested",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Nested"}]
                    ),
                )
            ],
        )
        source_id = nested.id
    headers = {"X-Forwarded-Email": _OWNER}
    before = len((await auth_client.get("/v1/sessions", headers=headers)).json()["data"])
    posts_before = len(auth_live_runner.posts)

    try:
        moving = (
            orchestration._mark_session_moving(source_id)
            if placement == "moving"
            else contextlib.nullcontext()
        )
        with moving:
            resp = await continue_session(auth_client, store, source_id, command, headers)
    finally:
        release_message.set()
        if message_task is not None:
            await message_task

    assert resp.status_code == status, resp.text
    assert message in resp.text
    after = len((await auth_client.get("/v1/sessions", headers=headers)).json()["data"])
    assert after == before
    assert auth_live_runner.superseded == []
    # Nothing reached the runner: no release, no new session initialized.
    sent = auth_live_runner.posts[posts_before:]
    assert [body for _path, body in sent if body.get("type") == "clear"] == []
    assert "/v1/sessions" not in [path for path, _body in sent]
    if placement != "moving":
        # A refused command leaves the session open to messages.
        assert not orchestration._session_is_moving(source_id)


@pytest.mark.parametrize("public", ["revoked", "kept"])
@pytest.mark.parametrize("command", COMMANDS)
async def test_continuation_keeps_the_original_sharing(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    auth_live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    public: str,
) -> None:
    """The session the command continues in is shared exactly as the original.

    Live viewers of the original are all redirected to it, so a reader can
    open it. It gets no creation-default sharing, even with every new session
    starting public: an original whose public link was revoked stays private,
    at every point of the handoff, while one still public stays public.
    """
    resolve_harness_as(monkeypatch, "claude-sdk")
    monkeypatch.setattr(
        auth_app.state, "default_public_sessions", lambda: DefaultPublicSessions.ALL
    )
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(auth_client, store, user=_OWNER)
    owner, reader = {"X-Forwarded-Email": _OWNER}, {"X-Forwarded-Email": _READER}
    stranger = {"X-Forwarded-Email": _STRANGER}
    shared = await auth_client.put(
        f"/v1/sessions/{source_id}/permissions",
        json={"user_id": _READER, "level": LEVEL_READ},
        headers=owner,
    )
    assert shared.status_code < 300, shared.text
    if public == "revoked":
        revoked = await auth_client.delete(
            f"/v1/sessions/{source_id}/permissions/{RESERVED_USER_PUBLIC}", headers=owner
        )
        assert revoked.status_code < 300, revoked.text
    assert (await auth_client.get(f"/v1/sessions/{source_id}", headers=stranger)).status_code == (
        200 if public == "kept" else 404
    )
    stranger_reads_while_placing: list[int] = []
    resolve_runner = sessions_module._get_runner_client

    async def read_as_stranger_while_placing(session_id: str, *args: Any, **kwargs: Any) -> Any:
        if session_id != source_id and not stranger_reads_while_placing:
            opened = await auth_client.get(f"/v1/sessions/{session_id}", headers=stranger)
            stranger_reads_while_placing.append(opened.status_code)
        return await resolve_runner(session_id, *args, **kwargs)

    monkeypatch.setattr(sessions_module, "_get_runner_client", read_as_stranger_while_placing)

    continued = await continue_session(auth_client, store, source_id, command, owner)

    assert continued.is_success, continued.text
    new_id = continued.json()["session_id"]
    assert auth_live_runner.superseded == [(source_id, new_id, command)]
    opened = await auth_client.get(f"/v1/sessions/{new_id}", headers=reader)
    assert opened.status_code == 200, opened.text
    # Read-only, as on the original.
    renamed = await auth_client.patch(
        f"/v1/sessions/{new_id}", json={"title": "mine"}, headers=reader
    )
    assert renamed.status_code == 403, renamed.text
    expected = 200 if public == "kept" else 404
    assert stranger_reads_while_placing == [expected]
    assert (await auth_client.get(f"/v1/sessions/{new_id}", headers=stranger)).status_code == (
        expected
    )


@pytest.mark.parametrize("command", COMMANDS)
async def test_a_session_whose_cap_cant_be_read_doesnt_continue(
    factory_app: tuple[FastAPI, httpx.AsyncClient, LiveRunner],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """A damaged cap refuses the continuation, before the runner is told anything, so
    the session never goes on at its user's own level."""
    _app, client, live_runner = factory_app
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store)
    store.set_labels(source_id, {_TURN_LEVEL_CAP_LABEL: "editor"})
    before = all_session_ids(db_uri)
    posts_before = len(live_runner.posts)

    refused = await continue_session(client, store, source_id, command)

    assert refused.status_code == 403, refused.text
    assert "level cap can't be read" in refused.text
    assert all_session_ids(db_uri) == before
    assert live_runner.superseded == []
    sent = live_runner.posts[posts_before:]
    assert [body for _path, body in sent if body.get("type") == "clear"] == []
    assert not orchestration._session_is_moving(source_id)


@pytest_asyncio.fixture
async def factory_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, LiveRunner]]:
    """An app with Factory enabled and a live runner for continuation."""
    from omnigent.server.auth import UnifiedAuthProvider

    authenticated = getattr(request, "param", False)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header") if authenticated else None,
        permission_store=SqlAlchemyPermissionStore(db_uri) if authenticated else None,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
    )
    async with (
        install_live_runner(app, monkeypatch) as runner,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Forwarded-Email": _OWNER} if authenticated else {},
        ) as client,
    ):
        yield app, client, runner


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    ("factory_app", "caller", "cap"),
    [
        pytest.param(True, "person", LEVEL_EDIT, id="person-editor"),
        pytest.param(False, "runner", LEVEL_EDIT, id="runner-editor"),
        pytest.param(False, "runner", None, id="runner-uncapped"),
    ],
    indirect=["factory_app"],
)
async def test_a_continuation_keeps_its_cap_configuration_and_tools(
    factory_app: tuple[FastAPI, httpx.AsyncClient, LiveRunner],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    cap: int | None,
    caller: str,
) -> None:
    """A continuation replaces its session, so it keeps the session's cap and what the
    session runs with: its agent and harness, its model settings and launch arguments,
    and the labels that choose its tools."""
    app, client, live_runner = factory_app
    resolve_harness_as(monkeypatch, "claude-sdk")
    store = SqlAlchemyConversationStore(db_uri)
    token = f"runner-{uuid.uuid4().hex}"
    runner_id = token_bound_runner_id(token) if caller == "runner" else _RUNNER_ID
    if caller == "runner":
        register_test_runner(app, runner_id, capabilities=[CAP_MCP_REGISTRY] if cap else [])
    try:
        source_id = await create_placed_session(client, store, runner_id=runner_id)
        tool_labels = {}
        if caller == "runner" and cap is not None:
            store.update_conversation(source_id, harness_override="claude-sdk")
            tool_labels = {
                FACTORY_MCP_SELECTION: "1",
                f"{MCP_SELECTION_PREFIX}github": "1",
                BROWSER_AGENT_TOOLS_LABEL: "on",
            }
        if cap is not None:
            # Written as the server's capped create writes them.
            store.set_labels(source_id, {**tool_labels, _TURN_LEVEL_CAP_LABEL: str(cap)})
        # No pending input moves to a continuation, including stale capped inputs.
        store.set_labels(
            source_id, {FORWARDED_INPUT_CAP_LABEL: '{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":2}'}
        )
        source = store.get_conversation(source_id)
        assert source is not None
        runner = {RUNNER_TUNNEL_TOKEN_HEADER: token} if caller == "runner" else {}
        continued = await continue_session(client, store, source_id, command, headers=runner)

        assert continued.status_code == (202 if command == "clear" else 200), continued.text
        new = store.get_conversation(continued.json()["session_id"])
        assert new is not None
        assert FORWARDED_INPUT_CAP_LABEL not in new.labels
        assert live_runner.superseded == [(source_id, new.id, command)]
        if cap is None:
            assert _TURN_LEVEL_CAP_LABEL not in new.labels
        else:
            assert new.labels.get(_TURN_LEVEL_CAP_LABEL) == source.labels[_TURN_LEVEL_CAP_LABEL]
        assert {key: new.labels.get(key) for key in tool_labels} == tool_labels
        assert (
            new.agent_id,
            new.harness_override,
            new.model_override,
            new.reasoning_effort,
            new.terminal_launch_args,
        ) == (
            source.agent_id,
            source.harness_override,
            source.model_override,
            source.reasoning_effort,
            source.terminal_launch_args,
        )
        assert new.runner_id == runner_id
        assert (new.host_id, new.workspace, new.git_branch) == (
            source.host_id,
            source.workspace,
            source.git_branch,
        )
    finally:
        if caller == "runner":
            app.state.tunnel_registry.deregister(runner_id)


@pytest.mark.parametrize("factory_app", [True], indirect=True)
@pytest.mark.parametrize("with_token", [False, True], ids=["person", "runner"])
async def test_a_capped_native_continuation_transfers_its_terminal_and_replays_a_completed_hook(
    factory_app: tuple[FastAPI, httpx.AsyncClient, LiveRunner],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    with_token: bool,
) -> None:
    """Replay a completed clear hook; this does not simulate a failed HTTP operation."""
    _app, client, live_runner = factory_app
    monkeypatch.setattr(
        sessions_module,
        "_get_runner_client_for_resource_access",
        sessions_module._get_runner_client,
    )
    resolve_harness_as(monkeypatch, "claude-native")
    store = SqlAlchemyConversationStore(db_uri)
    _app.state.host_store = HostStore(db_uri)
    _app.state.host_store.upsert_on_connect(host_id=_HOST_ID, name="laptop", user_id=_OWNER)
    new_id = await create_placed_session(client, store)
    store.set_labels(new_id, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    from omnigent.factory.role_launch import ROLE_CONTINUATION_SOURCE_LABEL_KEY
    from omnigent.native._native_supersession import clear_replacement_create_body
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.sandbox_profiles import SandboxProfileCatalog
    from tests.server.test_provider_sandbox_profiles import _BUILD, _Profiles, _Provider

    profiles = _Profiles(allowed={(_OWNER, current_workspace_id()): [_BUILD]})
    catalog = SandboxProfileCatalog(
        store,
        ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url="https://sandbox.example.test",
                token_ttl_s=100,
                provider="company",
                launcher_factory=lambda: _Provider(profiles),
                manages_profiles=True,
            )
        ),
    )
    _app.state.sandbox_profiles = catalog
    profile = catalog.resolve("build", provider="company", user_id=_OWNER)
    catalog.bind_session(new_id, profile)
    token = f"native-cap-{uuid.uuid4().hex}"
    store.replace_runner_id(new_id, token_bound_runner_id(token))
    register_test_runner(_app, token_bound_runner_id(token))
    snapshot_response = await client.get(f"/v1/sessions/{new_id}")
    assert snapshot_response.status_code == 200, snapshot_response.text
    snapshot = snapshot_response.json()
    assert snapshot["labels"][ROLE_CONTINUATION_SOURCE_LABEL_KEY] == new_id
    replacement = clear_replacement_create_body(
        snapshot, agent_id=snapshot["agent_id"], labels=dict(snapshot["labels"])
    )
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: token} if with_token else {}
    old_id = new_id
    before_native = all_session_ids(db_uri)
    wrong_runner = await client.post(
        "/v1/sessions",
        json=replacement,
        headers={RUNNER_TUNNEL_TOKEN_HEADER: "another-native-runner"},
    )
    assert wrong_runner.status_code == 403, wrong_runner.text
    forged = await client.post(
        "/v1/sessions",
        json={**replacement, "labels": {**snapshot["labels"], _TURN_LEVEL_CAP_LABEL: ""}},
        headers=headers,
    )
    assert forged.status_code == 400, forged.text
    assert all_session_ids(db_uri) == before_native
    # Plainly useful: the native create reads the saved cap apart from the clear and rewind
    # routes, so this is its only check that an unreadable cap refuses the replacement.
    store.set_labels(old_id, {_TURN_LEVEL_CAP_LABEL: "3"})
    damaged = (await client.get(f"/v1/sessions/{old_id}")).json()
    unreadable = await client.post(
        "/v1/sessions",
        json=clear_replacement_create_body(
            damaged, agent_id=damaged["agent_id"], labels=dict(damaged["labels"])
        ),
        headers=headers,
    )
    assert unreadable.status_code == 403, unreadable.text
    assert "level cap can't be read" in unreadable.text
    assert all_session_ids(db_uri) == before_native
    store.set_labels(old_id, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    # With forwarded caps on, a Slack request that may still run refuses the move, so it runs
    # and settles capped in the old session. A candidate end, which the /clear itself proves
    # final, is dropped rather than refusing the move or capping the new session.
    from omnigent.server.factory_turn_cap import (
        collapse_inputs,
        entries,
        reserve_input,
    )
    from omnigent.server.startup_inputs import StartupInputContext
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL

    _app.state.factory_forwarded_caps_enabled = lambda: True
    forwarded = ManagedStartupInputs(store, None)

    async def slack_request(session_id: str) -> str:
        event = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "From Slack"}]},
        )
        saved = await forwarded.enqueue(
            session_id,
            event,
            user_id=_OWNER,
            headers=Headers(),
            first=False,
            factory_level_cap=LEVEL_EDIT,
        )
        return saved.id

    def forwarded_caps(session_id: str) -> dict[str, int]:
        return entries(
            store.get_labels(session_id, (FORWARDED_INPUT_CAP_LABEL,)).get(
                FORWARDED_INPUT_CAP_LABEL
            )
        )

    waiting_id = await slack_request(old_id)
    reserve_input(store, old_id, "e" * 32, LEVEL_EDIT)
    collapse_inputs(store, old_id, ["e" * 32], "@" + "f" * 32)
    capped_snapshot = (await client.get(f"/v1/sessions/{old_id}")).json()
    waiting = await client.post(
        "/v1/sessions",
        json=clear_replacement_create_body(
            capped_snapshot,
            agent_id=capped_snapshot["agent_id"],
            labels=dict(capped_snapshot["labels"]),
        ),
        headers=headers,
    )
    assert waiting.status_code == 409, waiting.text
    assert "/clear also works once the Slack request has finished" in waiting.text
    assert all_session_ids(db_uri) == before_native
    assert forwarded_caps(old_id) == {waiting_id: LEVEL_EDIT}
    assert not store.get_labels(old_id, (FORWARDED_INPUTS_CLOSED_LABEL,))
    claim = StartupInputContext(_app, Headers(), _OWNER, waiting_id, factory_level_cap=LEVEL_EDIT)
    assert await claim.claim(store, old_id)
    # Once it has run it leaves the queue. Its cap is still labelled until the next move,
    # which drops it because the input is no longer saved.
    assert store.transition_pending_input(old_id, waiting_id, expected="incomplete", status=None)
    assert forwarded_caps(old_id) == {waiting_id: LEVEL_EDIT}
    # A move refused after it closed the queue, here on a copied internal label, reopens
    # the queue: a capped input then claims normally, and the next valid move goes ahead.
    from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY

    refused_move = await client.post(
        "/v1/sessions",
        json=clear_replacement_create_body(
            capped_snapshot,
            agent_id=capped_snapshot["agent_id"],
            labels={**capped_snapshot["labels"], ARCHIVED_AT_LABEL_KEY: "copied"},
        ),
        headers=headers,
    )
    assert refused_move.status_code == 400, refused_move.text
    assert "server-internal" in refused_move.text
    assert all_session_ids(db_uri) == before_native
    assert not store.get_labels(old_id, (FORWARDED_INPUTS_CLOSED_LABEL,))
    reopened_id = await slack_request(old_id)
    reopened = StartupInputContext(
        _app, Headers(), _OWNER, reopened_id, factory_level_cap=LEVEL_EDIT
    )
    assert await reopened.claim(store, old_id)
    assert store.transition_pending_input(old_id, reopened_id, expected="incomplete", status=None)
    from omnigent.harnesses.claude_native import forwarder
    from omnigent.harnesses.claude_native.bridge import (
        BRIDGE_ID_LABEL_KEY,
        prepare_bridge_dir,
        read_active_session_id,
        record_hook_event,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    bridge_dir = prepare_bridge_dir(old_id, bridge_id=old_id, workspace=tmp_path)
    record_hook_event(bridge_dir, {"hook_event_name": "SessionStart", "source": "clear"})
    failures: list[tuple[int, str]] = []

    async def record_failure(response: httpx.Response) -> None:
        if response.status_code >= 400:
            await response.aread()
            failures.append((response.status_code, response.text))

    async with httpx.AsyncClient(
        event_hooks={"response": [record_failure]},
        transport=client._transport,
        base_url="http://test",
        headers={**dict(client.headers), **headers},
    ) as native_client:
        state = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id=old_id
        )
        new_id = await forwarder._maybe_rotate_session_on_clear(
            client=native_client, session_id=old_id, bridge_dir=bridge_dir, state=state
        )
        assert new_id is not None, failures
        retried_state = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id=new_id
        )
        assert (
            await forwarder._maybe_rotate_session_on_clear(
                client=native_client, session_id=new_id, bridge_dir=bridge_dir, state=retried_state
            )
            is None
        )
    assert read_active_session_id(bridge_dir) == new_id
    assert all_session_ids(db_uri) == before_native | {new_id}
    if with_token:
        # The runner cannot detach its binding; the bridge still follows the replacement.
        assert failures == [
            (
                403,
                '{"error":{"code":"forbidden","message":"Agents cannot move or rebind sessions"}}',
            )
        ]
        assert store.get_conversation(old_id).runner_id == token_bound_runner_id(token)
    else:
        assert not failures
        assert store.get_conversation(old_id).runner_id is None
        assert store.get_conversation(old_id).labels[BRIDGE_ID_LABEL_KEY] == f"{old_id}-cleared"
    transfers = [(path, data) for path, data in live_runner.posts if path.endswith("/transfer")]
    assert transfers == [
        (
            f"/v1/sessions/{old_id}/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": new_id},
        )
    ]
    assert catalog.get_session_snapshot(new_id) == profile
    continued = store.get_conversation(new_id)
    assert continued.runner_id == token_bound_runner_id(token)
    assert (continued.host_id, continued.workspace, continued.git_branch) == (
        _HOST_ID,
        "/work/repo",
        "feature/parser",
    )
    assert store.get_labels(new_id, (_TURN_LEVEL_CAP_LABEL,)) == {
        _TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)
    }
    assert store.get_conversation(old_id).labels[_TURN_LEVEL_CAP_LABEL] == str(LEVEL_EDIT)

    # Exercise the inherited cap through real traffic after the replacement.
    prompt = "Continue in the replacement"
    before_input = len(live_runner.posts)
    delivered = await client.post(
        f"/v1/sessions/{new_id}/events",
        headers=headers,
        json={
            "type": "message",
            "data": {
                "role": "user",
                "stable_id": uuid.uuid4().hex,
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
    )
    assert delivered.status_code == 202, delivered.text
    await poll_until_async(
        lambda: any(
            path == f"/v1/sessions/{new_id}/events" and prompt in json.dumps(body)
            for path, body in live_runner.posts[before_input:]
        ),
        timeout_s=5,
    )
    assert store.get_labels(new_id, (_TURN_LEVEL_CAP_LABEL,)) == {
        _TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)
    }
    native_reply = await client.post(
        f"/v1/sessions/{new_id}/events",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "source_id": uuid.uuid4().hex,
                "response_id": "replacement-answer",
                "item_data": {
                    "role": "assistant",
                    "agent": "claude-native-ui",
                    "content": [{"type": "output_text", "text": "Replacement answered"}],
                },
            },
        },
    )
    assert native_reply.status_code == 202, native_reply.text
    reply_id = native_reply.json()["item_id"]
    saved_reply = store.get_item(new_id, reply_id)
    assert saved_reply is not None and saved_reply.response_id == "replacement-answer"
    assert isinstance(saved_reply.data, MessageData) and saved_reply.data.role == "assistant"
    assert saved_reply.data.content == [{"type": "output_text", "text": "Replacement answered"}]
    assert store.get_item(old_id, reply_id) is None
    assert store.get_labels(new_id, (_TURN_LEVEL_CAP_LABEL,)) == {
        _TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)
    }
    # A Slack request saved for the old session after the move closed its queue stays queued
    # and capped there, never typed into the terminal the new session took over.
    assert not store.get_labels(new_id, (FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL))
    assert forwarded_caps(old_id) == {}
    late_id = await slack_request(old_id)
    late = StartupInputContext(_app, Headers(), _OWNER, late_id, factory_level_cap=LEVEL_EDIT)
    assert not await late.claim(store, old_id)
    assert store.get_item(old_id, late_id).status == "in_progress"
    assert forwarded_caps(old_id) == {late_id: LEVEL_EDIT}
    # A session keeps its forwarded cap labels when the switch is turned off, and a native
    # /clear copies them. They are dropped rather than refusing every later /clear.
    store.set_labels(
        new_id,
        {
            FORWARDED_INPUT_CAP_LABEL: json.dumps({"@" + "a" * 32: LEVEL_EDIT}),
            FORWARDED_INPUTS_CLOSED_LABEL: "b" * 32,
        },
    )
    _app.state.factory_forwarded_caps_enabled = lambda: False
    switched_off = (await client.get(f"/v1/sessions/{new_id}")).json()
    assert FORWARDED_INPUT_CAP_LABEL in switched_off["labels"]
    cleared = await client.post(
        "/v1/sessions",
        json=clear_replacement_create_body(
            switched_off, agent_id=switched_off["agent_id"], labels=dict(switched_off["labels"])
        ),
        headers=headers,
    )
    assert cleared.is_success, cleared.text
    assert not store.get_labels(
        cleared.json()["id"], (FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL)
    )
