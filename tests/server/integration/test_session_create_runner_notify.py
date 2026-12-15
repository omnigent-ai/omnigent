"""A child create on its parent's runner records the runner notify, and never fails on it."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import build_agent_bundle, create_test_agent, register_test_runner

pytestmark = pytest.mark.asyncio

OWNER = "alice@example.com"
RUNNER = "runner_notify_001"
_HEADERS = {"X-Forwarded-Email": OWNER}


@pytest.mark.parametrize("notify", ["answers", "fails", "retired"])
@pytest.mark.parametrize("create", ["json", "bundled"])
async def test_child_create_records_its_runner_notify_and_never_fails_on_it(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    db_uri: str,
    notify: str,
    create: str,
) -> None:
    from omnigent.server.routes import sessions as sessions_mod

    posts: list[dict[str, Any]] = []
    entered = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sessions":
            posts.append(json.loads(request.content))
            if notify == "fails":
                # Anything the notify raises, a storage error included, stays best effort.
                raise OperationalError("SELECT 1", {}, Exception("database is gone"))
            if notify == "retired":
                entered.set()
                await asyncio.Event().wait()  # until the runner's tunnel is retired
        return httpx.Response(201, json={})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://runner")

    serving: list[httpx.AsyncClient] = []

    async def runner_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient | None:
        # No runner client while the parent binds; the child create then notifies this one.
        return serving[0] if serving else None

    monkeypatch.setattr(sessions_mod, "_get_runner_client", runner_client)
    register_test_runner(auth_app, RUNNER, owner=OWNER)
    agent = await create_test_agent(auth_client, user=OWNER)
    created = await auth_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", build_agent_bundle(name="lead"), "application/gzip")},
        headers=_HEADERS,
    )
    assert created.status_code == 201, created.text
    parent_id = created.json()["session_id"]
    bound = await auth_client.patch(
        f"/v1/sessions/{parent_id}", json={"runner_id": RUNNER}, headers=_HEADERS
    )
    assert bound.status_code == 200, bound.text
    serving.append(runner)

    with caplog.at_level(logging.WARNING):
        if create == "json":
            request = auth_client.post(
                "/v1/sessions",
                json={"agent_id": agent["id"], "parent_session_id": parent_id},
                headers=_HEADERS,
            )
        else:
            # A child uploaded with its own agent bundle (sys_session_create's config_path).
            request = auth_client.post(
                "/v1/sessions",
                data={"metadata": json.dumps({"parent_session_id": parent_id})},
                files={
                    "bundle": (
                        "agent.tar.gz",
                        build_agent_bundle(name="child"),
                        "application/gzip",
                    )
                },
                headers=_HEADERS,
            )
        created_child = asyncio.create_task(request)
        if notify == "retired":
            # The runner's tunnel goes away mid-notify: its attempt is retired, not the create.
            await asyncio.wait_for(entered.wait(), 10)
            auth_app.state.runner_session_initializer.invalidate_runner(RUNNER)
        response = await asyncio.wait_for(created_child, 30)

    assert response.status_code == 201, response.text
    body = response.json()
    child_id = body.get("id") or body.get("session_id")
    child = SqlAlchemyConversationStore(db_uri).get_conversation(child_id)
    assert child is not None and child.runner_id == RUNNER, child
    assert [post["session_id"] for post in posts] == [child_id]
    initializer = auth_app.state.runner_session_initializer
    # A notify that answered is this tunnel's setup of the child; a failed or retired one is not.
    assert initializer.is_initialized(child, runner) is (notify == "answers")
    failed = [r for r in caplog.records if "Failed to notify runner about" in r.message]
    assert len(failed) == (notify != "answers"), [r.message for r in caplog.records]
    await runner.aclose()


@pytest.mark.parametrize("create", ["json", "bundled"])
async def test_child_create_does_not_record_an_id_only_notify(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    create: str,
) -> None:
    # The envelope build fails, so the create sends the id-only body. That isn't a full
    # setup, so it must not be recorded as one: a later initialize() would reuse it.
    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.routes.sessions import routes_core

    def no_envelope(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ValueError("envelope unavailable")

    monkeypatch.setattr(routes_core, "build_runner_session_init_payload", no_envelope)
    monkeypatch.setattr(helpers, "build_runner_session_init_payload", no_envelope)
    posts: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sessions":
            posts.append(json.loads(request.content))
        return httpx.Response(201, json={})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://runner")
    serving: list[httpx.AsyncClient] = []

    async def runner_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient | None:
        return serving[0] if serving else None

    monkeypatch.setattr(sessions_mod, "_get_runner_client", runner_client)
    register_test_runner(auth_app, RUNNER, owner=OWNER)
    agent = await create_test_agent(auth_client, user=OWNER)
    created = await auth_client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", build_agent_bundle(name="lead"), "application/gzip")},
        headers=_HEADERS,
    )
    assert created.status_code == 201, created.text
    parent_id = created.json()["session_id"]
    bound = await auth_client.patch(
        f"/v1/sessions/{parent_id}", json={"runner_id": RUNNER}, headers=_HEADERS
    )
    assert bound.status_code == 200, bound.text
    serving.append(runner)

    if create == "json":
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": agent["id"], "parent_session_id": parent_id},
            headers=_HEADERS,
        )
    else:
        response = await auth_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"parent_session_id": parent_id})},
            files={
                "bundle": ("agent.tar.gz", build_agent_bundle(name="child"), "application/gzip")
            },
            headers=_HEADERS,
        )

    assert response.status_code == 201, response.text
    body = response.json()
    child_id = body.get("id") or body.get("session_id")
    child = SqlAlchemyConversationStore(db_uri).get_conversation(child_id)
    assert child is not None and child.runner_id == RUNNER, child
    # The runner still got the id-only notify, but it isn't recorded as the child's setup.
    assert [(post["session_id"], "session_init" in post) for post in posts] == [(child_id, False)]
    assert auth_app.state.runner_session_initializer.is_initialized(child, runner) is False
    await runner.aclose()
