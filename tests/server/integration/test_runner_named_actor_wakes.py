"""Deferred runner wakes name the user who owns them, and the server checks that user.

A background-task result, a runner-kept timer, a late workflow answer or a sub-agent
result each start a later turn through a runner-originated message. Such a wake names
the user whose turn created the deferred work. When that user can no longer edit the
session, the server records one notice and starts no turn. ``OMNIGENT_DEFERRED_WAKE_ACTOR=0``
restores the previous attribution.

Runner-side attribution is covered in ``tests/runner/test_deferred_wake_actor.py``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest import mock

import httpx
import pytest

from omnigent.entities.conversation import ErrorData
from omnigent.runner import subagent_work
from omnigent.runner.app import create_runner_app
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent

ALICE = "alice@example.com"
COLLABORATOR = "collaborator@example.com"
OWNER = "owner@example.com"
TURN_ACTOR_LABEL = "omnigent.turn_actor"
RUNNER_TOKEN = "runner-named-actor-" + "0" * 32
SWITCH_ENV_VAR = "OMNIGENT_DEFERRED_WAKE_ACTOR"


@pytest.fixture(autouse=True)
def _multi_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model a deployed multi-user server, where the edit-access check applies."""
    from omnigent.server.routes import _auth_helpers

    monkeypatch.setattr(_auth_helpers, "local_single_user_enabled", lambda: False)


@pytest.fixture()
def route_stores(db_uri: str) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    return SqlAlchemyConversationStore(db_uri), SqlAlchemyPermissionStore(db_uri)


@pytest.fixture()
def runner_forwards(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record the events forwarded to the session's runner; the stub runner has no stream."""
    forwarded: list[dict[str, Any]] = []

    async def runner_handler(request: httpx.Request) -> httpx.Response:
        forwarded.append(json.loads(request.content) if request.content else {})
        return httpx.Response(200, json={"queued": True})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(runner_handler), base_url="http://192.0.2.11"
    )

    async def bound_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return runner_client

    async def no_stream_relay(*_args: Any, **_kwargs: Any) -> None:
        # Attribution is decided before the relay, so the stub runner needs no output stream.
        return None

    monkeypatch.setattr(routes_events, "_get_runner_client", bound_runner_client)
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", no_stream_relay)
    return forwarded


async def _runner_bound_session(
    client: httpx.AsyncClient, conversations: SqlAlchemyConversationStore
) -> str:
    agent = await create_test_agent(client, name="runner-named-actor", user=OWNER)
    session_id: str = agent["_session_id"]
    conversations.set_runner_id(session_id, token_bound_runner_id(RUNNER_TOKEN))
    return session_id


async def _post_runner_wake(
    client: httpx.AsyncClient, session_id: str, created_by: str, *, deferred: bool = True
) -> httpx.Response:
    data: dict[str, Any] = {
        "role": "user",
        "content": [{"type": "input_text", "text": "[Background task completed]"}],
    }
    if deferred:
        data["origin"] = subagent_work.DEFERRED_WAKE_ORIGIN
    return await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "created_by": created_by, "data": data},
        headers={"X-Forwarded-Email": OWNER, RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN},
    )


def _turn_actor(conversations: SqlAlchemyConversationStore, session_id: str) -> str | None:
    stored = conversations.get_conversation(session_id)
    assert stored is not None
    return (stored.labels or {}).get(TURN_ACTOR_LABEL)


class TestRunnerNamedActorRoute:
    """The events route, receiving a runner's wake that names a user."""

    @pytest.mark.asyncio
    async def test_wake_naming_an_actor_without_edit_leaves_a_notice_and_starts_no_turn(
        self,
        auth_client: httpx.AsyncClient,
        route_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
        runner_forwards: list[dict[str, Any]],
    ) -> None:
        conversations, _permissions = route_stores
        session_id = await _runner_bound_session(auth_client, conversations)

        response = await _post_runner_wake(auth_client, session_id, COLLABORATOR)

        assert response.status_code < 300, response.text
        assert response.json()["queued"] is False
        assert response.json()[subagent_work.DEFERRED_WAKE_NOT_RUN_KEY] is True
        assert runner_forwards == []
        assert _turn_actor(conversations, session_id) != OWNER
        [notice] = conversations.list_items(session_id).data
        assert notice.type == "error"
        assert isinstance(notice.data, ErrorData)
        assert notice.data.code == session_helpers._DEFERRED_WAKE_NOT_RUN_CODE
        assert notice.data.level == "info"
        assert COLLABORATOR not in notice.data.message
        assert notice.created_by is None

    @pytest.mark.asyncio
    async def test_repeated_wakes_for_an_actor_without_edit_collapse_into_one_notice(
        self,
        auth_client: httpx.AsyncClient,
        route_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
        runner_forwards: list[dict[str, Any]],
    ) -> None:
        conversations, _permissions = route_stores
        session_id = await _runner_bound_session(auth_client, conversations)

        for _ in range(3):
            response = await _post_runner_wake(auth_client, session_id, COLLABORATOR)
            assert response.status_code < 300, response.text

        notices = [
            item
            for item in conversations.list_items(session_id).data
            if item.type == "error"
            and isinstance(item.data, ErrorData)
            and item.data.code == session_helpers._DEFERRED_WAKE_NOT_RUN_CODE
        ]
        assert len(notices) == 1
        assert runner_forwards == []

    @pytest.mark.asyncio
    async def test_switch_off_restores_the_previous_attribution_for_the_same_wake(
        self,
        auth_client: httpx.AsyncClient,
        route_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
        runner_forwards: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conversations, _permissions = route_stores
        session_id = await _runner_bound_session(auth_client, conversations)
        monkeypatch.setenv(SWITCH_ENV_VAR, "0")

        response = await _post_runner_wake(auth_client, session_id, COLLABORATOR)

        assert response.status_code < 300, response.text
        assert subagent_work.DEFERRED_WAKE_NOT_RUN_KEY not in response.json()
        assert len(runner_forwards) == 1
        assert _turn_actor(conversations, session_id) != COLLABORATOR
        assert not [
            item
            for item in conversations.list_items(session_id).data
            if isinstance(item.data, ErrorData)
            and item.data.code == session_helpers._DEFERRED_WAKE_NOT_RUN_CODE
        ]

    @pytest.mark.asyncio
    async def test_wake_naming_an_editor_runs_as_that_editor(
        self,
        auth_client: httpx.AsyncClient,
        route_stores: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore],
        runner_forwards: list[dict[str, Any]],
    ) -> None:
        conversations, permissions = route_stores
        session_id = await _runner_bound_session(auth_client, conversations)
        permissions.grant(COLLABORATOR, session_id, LEVEL_EDIT)

        response = await _post_runner_wake(auth_client, session_id, COLLABORATOR)

        assert response.status_code < 300, response.text
        assert subagent_work.DEFERRED_WAKE_NOT_RUN_KEY not in response.json()
        assert _turn_actor(conversations, session_id) == COLLABORATOR


class TestNotRunSubagentWake:
    """The runner app, given a server that records a departed collaborator's wake as not run."""

    _PARENT = "5f0d5a5f7f2a4be7b6a13f6a9f1c2d3e"

    @pytest.fixture(autouse=True)
    def _inbox(self) -> Any:
        self.wake_posts: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        subagent_work._session_inboxes_ref[self._PARENT] = self.inbox
        yield
        subagent_work._session_inboxes_ref.pop(self._PARENT, None)

    def _server(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/v1/sessions/{self._PARENT}/events":
            body = json.loads(request.content)
            self.wake_posts.append(body)
            if body.get("created_by") == COLLABORATOR:
                return httpx.Response(
                    202, json={"queued": False, subagent_work.DEFERRED_WAKE_NOT_RUN_KEY: True}
                )
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(200, json={})

    async def _complete(self, runner: httpx.AsyncClient, child_id: str, created_by: str) -> None:
        subagent_work.register_subagent_work(
            parent_session_id=self._PARENT,
            child_session_id=child_id,
            agent="researcher",
            title=child_id,
            created_by=created_by,
        )
        try:
            response = await runner.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "done"},
                },
            )
        finally:
            subagent_work.unregister_subagent_work(child_id)
        assert response.status_code == 204, response.text

    async def _wait_for_wakes(self, count: int) -> None:
        async def wait() -> None:
            while len(self.wake_posts) < count:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait(), timeout=5.0)
        for _ in range(20):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_departed_actors_wake_does_not_block_the_owners_later_result(self) -> None:
        server_client = httpx.AsyncClient(
            base_url="http://server", transport=httpx.MockTransport(self._server)
        )
        async with server_client:
            # The events route needs a process manager; a child status report never reaches it.
            app = create_runner_app(process_manager=mock.Mock(), server_client=server_client)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner:
                await self._complete(runner, "6f5e4d3c2b1a0f9e8d7c6b5a4f3e2d1c", COLLABORATOR)
                await self._wait_for_wakes(1)
                await self._complete(runner, "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f", OWNER)
                await self._wait_for_wakes(2)

        actors = [post.get("created_by") for post in self.wake_posts]
        assert actors == [COLLABORATOR, OWNER]
        assert self.inbox.qsize() == 2


class TestNotRunAsyncResultWake:
    """The runner app keeps each unread async result's actor across a not-run wake."""

    _PARENT = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        self.wake_posts: list[dict[str, Any]] = []
        self.owner_down = True
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        subagent_work._session_inboxes_ref[self._PARENT] = self.inbox

        async def _no_retry_sleep(_delay: float) -> None:
            return None

        monkeypatch.setattr(subagent_work, "_wake_retry_sleep", _no_retry_sleep)
        yield
        subagent_work._session_inboxes_ref.pop(self._PARENT, None)

    def _server(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/v1/sessions/{self._PARENT}/events":
            body = json.loads(request.content)
            self.wake_posts.append(body)
            if body.get("created_by") == COLLABORATOR:
                return httpx.Response(
                    202, json={"queued": False, subagent_work.DEFERRED_WAKE_NOT_RUN_KEY: True}
                )
            if self.owner_down:
                return httpx.Response(503, json={"error": "RUNNER_UNAVAILABLE"})
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(200, json={})

    async def _settle(self, count: int) -> None:
        async def wait() -> None:
            while len(self.wake_posts) < count:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait(), timeout=5.0)
        for _ in range(20):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_owners_older_result_is_announced_after_a_departed_actors_wake_is_not_run(
        self,
    ) -> None:
        server_client = httpx.AsyncClient(
            base_url="http://server", transport=httpx.MockTransport(self._server)
        )
        async with server_client:
            app = create_runner_app(process_manager=mock.Mock(), server_client=server_client)
            wake = app.state.wake_on_async_result
            # The owner's result lands while the server is down: its wake fails.
            self.inbox.put_nowait(
                {"handle_id": "handle_owner", "tool_name": "slow", "status": "completed"}
            )
            wake(self._PARENT, "handle_owner", "slow", "completed", created_by=OWNER)
            await self._settle(subagent_work._WAKE_POST_MAX_ATTEMPTS)
            self.owner_down = False
            # The departed collaborator's later result: its wake is not run.
            self.inbox.put_nowait(
                {"handle_id": "handle_collab", "tool_name": "slow", "status": "completed"}
            )
            wake(self._PARENT, "handle_collab", "slow", "completed", created_by=COLLABORATOR)
            await self._settle(subagent_work._WAKE_POST_MAX_ATTEMPTS + 2)

        actors = [post.get("created_by") for post in self.wake_posts]
        attempts = subagent_work._WAKE_POST_MAX_ATTEMPTS
        assert actors == [OWNER] * attempts + [COLLABORATOR, OWNER]
