"""Shared setup for Otto's app-level tests: an app with the assistant wired, and people to call it.

The create hook is replaced by one that writes a real session row, so these tests exercise
provisioning and the routes without launching a sandbox. The real create path has its own test.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import _ensure_default_agents, create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.helpers import FakeSandboxLauncher

CreateHook = Callable[..., Any]


def managed_deployment() -> ManagedSandboxDeployment:
    """A deployment that can launch managed sandboxes, with a launcher that provisions nothing."""
    return ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            provider="company",
            server_url="https://test.example",
            token_ttl_s=100,
            launcher_factory=lambda: FakeSandboxLauncher(),
        )
    )


def build_app(
    db_uri: str,
    tmp_path: Path,
    *,
    managed: bool = True,
    header_sign_in: bool = True,
    assistant_on: bool = True,
) -> FastAPI:
    """An app with Otto's profile store, built-in agents seeded and session creation faked.

    :param managed: Whether the deployment can launch managed sandboxes.
    :param header_sign_in: Whether requests name their person in ``X-Forwarded-Email``.
    :param assistant_on: Whether the ``assistant`` feature is on.
    """
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=cache,
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        sandbox_config=managed_deployment() if managed else None,
        host_store=HostStore(db_uri),
        inbox_item_store=SqlAlchemyInboxItemStore(db_uri),
        assistant_profile_store=AssistantProfileStore(db_uri),
        auth_provider=(
            UnifiedAuthProvider(source="header", local_single_user=False)
            if header_sign_in
            else None
        ),
        # Without sign-in, create_app takes no permission store.
        permission_store=SqlAlchemyPermissionStore(db_uri) if header_sign_in else None,
        feature_flags=resolve_feature_flags(
            {"OMNIGENT_FEATURES": "assistant"} if assistant_on else {}
        ),
    )
    # The lifespan seeds built-in agents; these tests skip it.
    _ensure_default_agents(agents, artifacts, cache)
    app.state.test_conversations = conversations
    return app


def fake_session_create(
    app: FastAPI, *, created: list[dict[str, Any]], delay_s: float = 0.0
) -> None:
    """Replace the session create with one that writes the row and runs the label hook.

    :param created: Receives each create payload, so tests can see the runtime chosen.
    :param delay_s: Pauses before the row is written, to widen a race.
    """
    conversations: SqlAlchemyConversationStore = app.state.test_conversations
    permissions: SqlAlchemyPermissionStore | None = app.state.permission_store

    async def create(
        request: Any, user_id: str | None, payload: dict[str, Any], before_launch: Any
    ) -> Any:
        del request
        created.append(dict(payload))
        if delay_s:
            await asyncio.sleep(delay_s)
        conversation = await asyncio.to_thread(
            conversations.create_conversation,
            title=payload.get("title"),
            agent_id=payload["agent_id"],
            host_id=payload.get("host_id"),
            workspace=payload.get("workspace"),
        )
        if user_id is not None and permissions is not None:
            await asyncio.to_thread(permissions.ensure_user, user_id)
            await asyncio.to_thread(permissions.grant, user_id, conversation.id, LEVEL_OWNER)
        await before_launch(conversation.id)
        return SimpleNamespace(id=conversation.id)

    app.state.project_session_create = create


@asynccontextmanager
async def person(app: FastAPI, email: str | None = None) -> AsyncIterator[httpx.AsyncClient]:
    """A client for *email*'s requests, or an anonymous one when *email* is ``None``."""
    headers = {"X-Forwarded-Email": email} if email is not None else {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    ) as client:
        yield client
