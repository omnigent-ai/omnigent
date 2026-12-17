"""A message to a dormant Databricks sandbox whose owner hasn't connected gets a 409, not a 503.

Harness: the production ``create_app`` in-process, driven over its HTTP routes
with an ASGI client. The sandbox provider is the real ``DatabricksSandboxLauncher``
built from the YAML ``sandbox:`` parse path. Only the owner resolver is bound, and
it returns ``None`` (the owner has no Databricks connection), exactly as the server
does when the owner has never connected. ``resume()`` then refuses from
``_resolve_owner()`` before any network call, so nothing here is faked.

The same file runs on the base branch and the PR branch. It imports only names
that exist on both, and compares plain strings and status codes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from omnigent.onboarding.sandboxes.databricks_sandbox import _NOT_CONNECTED_MESSAGE
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_HOST_ID = "d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0"
_SANDBOX_ID = "sb-dormant-owner"
_WORKSPACE_HOST = "https://ws.example.cloud.databricks.com"
_MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "wake up"}]},
}


def _owner_without_connection(_user: str) -> None:
    """The owner resolver for an owner who has not connected Databricks."""


@dataclass
class _Env:
    """The in-process app and the stores and client that drive it."""

    app: FastAPI
    client: AsyncClient
    host_store: HostStore
    conv_store: SqlAlchemyConversationStore


def _build_app(db_uri: str, root: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(root / "artifacts"))
    cfg = parse_sandbox_config(
        {
            "provider": "databricks",
            "server_url": "https://omnigent.example.com",
            "databricks": {"workspace_host": _WORKSPACE_HOST},
        }
    )
    assert cfg is not None
    cfg = replace(cfg, owner_credentials={"databricks": _owner_without_connection})
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=root / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        host_store=HostStore(db_uri),
        sandbox_config=cfg,
    )


@pytest_asyncio.fixture()
async def dormant_owner_env(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
) -> AsyncIterator[_Env]:
    """The production app with a Databricks ``sandbox:`` config and no owner connection."""
    app = _build_app(db_uri, tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield _Env(
            app=app,
            client=client,
            host_store=HostStore(db_uri),
            conv_store=SqlAlchemyConversationStore(db_uri),
        )


def _register_dormant_host(host_store: HostStore) -> None:
    """A stopped Databricks sandbox the session's owner created, with no live tunnel."""
    host_store.register_managed_host(
        host_id=_HOST_ID,
        name="managed-dormant-owner",
        user_id=RESERVED_USER_LOCAL,
        token="tok-dormant-owner",
        provider="databricks",
        sandbox_id=_SANDBOX_ID,
        token_expires_at=2**31 - 1,
    )


async def _session_bound_to_dormant_host(env: _Env) -> str:
    agent = await create_test_agent(env.client, name="owner-refusal-agent")
    resp = await env.client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]
    env.conv_store.set_host_id(session_id, _HOST_ID, workspace="/root/workspace")
    return session_id


async def _send_message(client: AsyncClient, session_id: str) -> Any:
    return await client.post(f"/v1/sessions/{session_id}/events", json=_MESSAGE)


async def test_message_to_a_sandbox_whose_owner_has_not_connected_is_a_409(
    dormant_owner_env: _Env,
) -> None:
    env = dormant_owner_env
    _register_dormant_host(env.host_store)
    session_id = await _session_bound_to_dormant_host(env)

    resp = await _send_message(env.client, session_id)

    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == "conflict", resp.text
    assert _NOT_CONNECTED_MESSAGE in error["message"], resp.text
    assert "retry-after" not in resp.headers


async def test_refused_message_records_nothing_and_keeps_the_host(
    dormant_owner_env: _Env,
) -> None:
    env = dormant_owner_env
    _register_dormant_host(env.host_store)
    session_id = await _session_bound_to_dormant_host(env)

    resp = await _send_message(env.client, session_id)

    assert resp.status_code == 409, resp.text
    assert env.conv_store.list_items(session_id, type="message").data == []
    assert env.conv_store.list_pending_inputs(session_id) == []
    host = env.host_store.get_host(_HOST_ID)
    assert host is not None
    assert host.sandbox_id == _SANDBOX_ID
    assert not env.host_store.is_online(_HOST_ID)


async def test_second_message_gets_the_same_409(dormant_owner_env: _Env) -> None:
    env = dormant_owner_env
    _register_dormant_host(env.host_store)
    session_id = await _session_bound_to_dormant_host(env)

    first = await _send_message(env.client, session_id)
    second = await _send_message(env.client, session_id)

    assert first.status_code == 409, first.text
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "conflict"
    assert _NOT_CONNECTED_MESSAGE in second.json()["error"]["message"]
    assert env.conv_store.list_items(session_id, type="message").data == []


async def test_published_sandbox_status_is_failed_with_the_same_text(
    dormant_owner_env: _Env,
) -> None:
    env = dormant_owner_env
    _register_dormant_host(env.host_store)
    session_id = await _session_bound_to_dormant_host(env)

    refused = await _send_message(env.client, session_id)
    assert refused.status_code == 409, refused.text

    snapshot = await env.client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, snapshot.text
    status = snapshot.json().get("sandbox_status")
    assert status is not None, snapshot.text
    assert status["stage"] == "failed", status
    assert status["error"] == _NOT_CONNECTED_MESSAGE, status
