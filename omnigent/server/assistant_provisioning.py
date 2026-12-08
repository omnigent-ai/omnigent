"""Create a person's Otto session on their first open.

The session runs the built-in assistant agent. It sits in no project, and the server
writes its ``omnigent.assistant`` label before launch. A session is created only when a
runtime is available: a managed sandbox if the deployment has one, otherwise the
person's own connected host, with its home directory as the workspace. Without either,
the open reports Otto as offline, and no session is created.

Creation is race-safe. The claim in :class:`AssistantProfileStore` lets one open create
the session, and the rest see it bound or wait. The create and bind run in their own task,
so a client that disconnects mid-create cannot leave a claim with no session.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID, set_assistant_label
from omnigent.server.assistant_settings import assistant_permission_mode
from omnigent.server.routes._session_create_validation import _authorize_host_for_workspace
from omnigent.server.routes._workspace_validation import _ask_host_stat
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

ASSISTANT_SESSION_TITLE = "Otto"
OFFLINE_NO_RUNTIME = (
    "Otto needs a managed sandbox or a host connected to your account, and neither is available."
)
OFFLINE_NOT_SEEDED = "Otto isn't set up on this server."
OFFLINE_START_FAILED = "Otto couldn't start. Try again in a moment."


@dataclass(frozen=True)
class AssistantStart:
    """Where a person's Otto session stands after an open.

    :param session_id: The bound session, or ``None`` when there is none yet.
    :param offline_reason: Why Otto can't start yet, or ``None`` when it is starting.
    """

    session_id: str | None
    offline_reason: str | None = None


async def ensure_assistant_session(
    request: Request,
    owner: str,
    *,
    user_id: str | None,
    profiles: AssistantProfileStore,
    conversations: ConversationStore,
) -> AssistantStart:
    """Return *owner*'s Otto session, creating it on first use.

    :param owner: The canonical owner id, which the label and the profile use.
    :param user_id: The caller's identity for the create, ``None`` on a local server.
    :returns: The session, or why there is none: a create in progress, or no runtime.
    """
    current = await asyncio.to_thread(profiles.get, owner)
    if current is not None and current.session_id is not None:
        return AssistantStart(current.session_id)
    agent_store = getattr(request.app.state, "agent_store", None)
    if agent_store is None or await asyncio.to_thread(agent_store.get, ASSISTANT_AGENT_ID) is None:
        return AssistantStart(None, OFFLINE_NOT_SEEDED)
    runtime = await _runtime_payload(request, owner)
    if runtime is None:
        return AssistantStart(None, OFFLINE_NO_RUNTIME)
    claim = await asyncio.to_thread(profiles.claim, owner)
    if claim.session_id is not None:
        return AssistantStart(claim.session_id)
    if not claim.claimed:
        return AssistantStart(None)
    # Shielded: the create and bind finish even if this request is cancelled.
    task = asyncio.create_task(
        _create_and_bind(request, owner, user_id, runtime, profiles, conversations)
    )
    task.add_done_callback(_log_failure)
    try:
        return AssistantStart(await asyncio.shield(task))
    except (OmnigentError, SQLAlchemyError):
        # The failure is logged by the task's callback; the person sees it as offline.
        return AssistantStart(None, OFFLINE_START_FAILED)


async def _create_and_bind(
    request: Request,
    owner: str,
    user_id: str | None,
    runtime: dict[str, Any],
    profiles: AssistantProfileStore,
    conversations: ConversationStore,
) -> str | None:
    create = getattr(request.app.state, "project_session_create", None)
    if create is None:
        await asyncio.to_thread(profiles.release, owner)
        raise OmnigentError(
            "Sessions can't be created on this server", code=ErrorCode.INTERNAL_ERROR
        )

    settings = await asyncio.to_thread(profiles.get_settings, owner)

    async def label_session(session_id: str) -> None:
        # Server-owned, so it is written before launch and never taken from the client.
        await asyncio.to_thread(
            lambda: set_assistant_label(
                conversations,
                session_id,
                owner,
                permission_mode=assistant_permission_mode(settings),
            )
        )

    payload = {"agent_id": ASSISTANT_AGENT_ID, "title": ASSISTANT_SESSION_TITLE, **runtime}
    try:
        created = await create(request, user_id, payload, label_session)
    except Exception:
        await asyncio.to_thread(profiles.release, owner)
        raise
    created_id = getattr(created, "id", None) or getattr(created, "session_id", None)
    if not isinstance(created_id, str):
        raise OmnigentError(
            "Otto's session was created without an id", code=ErrorCode.INTERNAL_ERROR
        )
    session_id = normalize_uuid(created_id)
    bound = await asyncio.to_thread(profiles.bind, owner, session_id)
    if bound != session_id:
        _logger.warning("Another open bound Otto first; the session created here stays unbound")
    return bound


async def _runtime_payload(request: Request, owner: str) -> dict[str, Any] | None:
    """Where Otto runs: a managed sandbox, else the owner's home on a connected host."""
    state = request.app.state
    deployment = getattr(state, "sandbox_config", None)
    if deployment is not None and deployment.managed_launch_supported:
        return {"host_type": "managed"}
    registry = getattr(state, "host_registry", None)
    if registry is None:
        return None
    for host_id in registry.online_host_ids():
        connection = registry.get(host_id)
        if connection is None or connection.owner != owner:
            continue
        if connection.registered_with_managed_token:
            continue
        try:
            await _authorize_host_for_workspace(
                user_id=owner,
                host_id=host_id,
                host_store=getattr(state, "host_store", None),
                host_registry=registry,
            )
            home = await _ask_host_stat(host_registry=registry, host_conn=connection, path="~")
        except Exception:
            _logger.info("Otto skipped host %s: its home is unavailable", host_id, exc_info=True)
            continue
        if home.get("exists") and home.get("type") == "directory" and home.get("canonical_path"):
            return {
                "host_type": "external",
                "host_id": host_id,
                "workspace": home["canonical_path"],
            }
    return None


def _log_failure(task: asyncio.Task[str | None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        _logger.warning("Otto's session could not be created", exc_info=task.exception())
