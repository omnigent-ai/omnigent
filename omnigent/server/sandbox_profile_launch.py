"""Resolve immutable sandbox profiles at session and host launch boundaries."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores import ConversationStore

if TYPE_CHECKING:
    from omnigent.entities import Project

_logger = logging.getLogger(__name__)


async def prepare_profile(
    request: Request,
    body: Any,
    *,
    user_id: str | None = None,
    inherited_session_id: str | None = None,
    inherits_runner: bool = False,
    project: Project | None = None,
    factory_active: bool | None = None,
    workspaces: list[str] | None = None,
) -> dict[str, Any] | None:
    """Resolve a selection, inherit an already-authorized session's, or use the default.

    :param workspaces: The launch's effective repositories when they differ from the body's.
    """
    catalog = getattr(request.app.state, "sandbox_profiles", None)
    snapshot = (
        await asyncio.to_thread(catalog.get_session_snapshot, inherited_session_id)
        if catalog is not None
        and body.sandbox_profile_id is None
        and inherited_session_id is not None
        and (
            getattr(body, "parent_session_id", None) is not None
            or getattr(body, "side_chat", False)
        )
        else None
    )
    provider = body.sandbox_provider
    deployment = getattr(request.app.state, "sandbox_config", None)
    if (
        body.host_type == "managed"
        and not (
            inherits_runner
            and provider is None
            and body.sandbox_profile_id is None
            and getattr(body, "host_id", None) is None
        )
        and deployment is not None
        and getattr(deployment, "factory_allowed_providers", None) is not None
    ):
        if snapshot is not None:
            provider = provider or snapshot["provider"]
        factory = getattr(request.app.state, "factory", None)
        active = factory_active
        if active is None and project is not None:
            active = (
                factory is not None
                and factory.may_be_enabled()
                and await asyncio.to_thread(factory.project_active, project)
            )
        provider, selected_profile = await asyncio.to_thread(
            deployment.factory_provider,
            provider,
            user_id or RESERVED_USER_LOCAL,
            project.id if project is not None else getattr(body, "project_id", None),
            factory_active=active,
            catalog=catalog,
            profile_id=body.sandbox_profile_id,
            profile_revision=body.sandbox_profile_revision,
            multi_repo=len(body.workspaces or [] if workspaces is None else workspaces) > 1,
        )
        body.sandbox_provider = provider
        if selected_profile is not None:
            return selected_profile
    if body.sandbox_profile_id is not None:
        if catalog is None:
            raise OmnigentError("Sandbox profiles are unavailable", code=ErrorCode.INVALID_INPUT)
        return await asyncio.to_thread(
            catalog.resolve,
            body.sandbox_profile_id,
            expected_revision=body.sandbox_profile_revision,
            provider=provider,
            user_id=user_id,
        )
    if catalog is None:
        deployment = getattr(request.app.state, "sandbox_config", None)
        if body.host_type == "managed" and deployment is not None:
            entry = deployment.for_provider(provider) if provider else deployment.default
            if entry is not None and entry.managed_launch_supported and entry.manages_profiles:
                raise OmnigentError(
                    "This provider requires sandbox profiles; enable the sandbox_profiles feature",
                    code=ErrorCode.INVALID_INPUT,
                )
        return None
    if snapshot is not None:
        snapshot = await asyncio.to_thread(catalog.inherit_snapshot, snapshot, user_id)
        if body.sandbox_provider not in (None, snapshot["provider"]):
            raise OmnigentError(
                "Choose a new sandbox profile to change the inherited provider",
                code=ErrorCode.INVALID_INPUT,
            )
    elif body.host_type == "managed":
        snapshot = await asyncio.to_thread(catalog.default_selection, provider, user_id=user_id)
        if snapshot is None:
            await asyncio.to_thread(catalog.require_selection, provider, user_id=user_id)
    return snapshot


async def record_profile(
    request: Request,
    session_id: str,
    snapshot: dict[str, Any] | None,
    conversation_store: ConversationStore,
    *,
    cleanup_on_failure: bool = True,
) -> None:
    if snapshot is not None:
        try:
            # Joined, so a create undone after a cancellation deletes its labels too.
            await to_thread_joined(
                request.app.state.sandbox_profiles.bind_session, session_id, snapshot
            )
        except Exception:
            try:
                if cleanup_on_failure:
                    await conversation_store.delete_conversation(session_id)
            except Exception:
                _logger.exception("Failed to remove session after sandbox profile binding failed")
            raise


async def saved_profile(
    catalog: Any,
    session_id: str,
    *,
    user_id: str | None,
    host_id: str | None = None,
    bind_host: bool = True,
) -> dict[str, Any] | None:
    """Recheck authorization without replacing the accepted provider reference."""
    if catalog is None:
        return None
    host_snapshot = None
    if host_id is not None:
        host_snapshot = await asyncio.to_thread(
            catalog.require_session_host,
            session_id,
            host_id,
            user_id=user_id,
            bind=bind_host,
        )
    snapshot = await asyncio.to_thread(catalog.get_session_snapshot, session_id)
    if snapshot is None and not bind_host:
        # A reset automation adopts the host's profile when provisioning binds its workspace.
        snapshot = host_snapshot
    if snapshot is not None:
        await asyncio.to_thread(catalog.validate_snapshot, snapshot, user_id=user_id)
    return snapshot


async def default_profile_for_unrecorded_host(
    catalog: Any,
    session_id: str,
    host_id: str,
    provider: str | None,
    *,
    user_id: str | None,
) -> dict[str, Any] | None:
    """Give a scheduled reset session the default profile when its host's profile is unknown.

    A host's profile is recorded only on the sessions bound to it. Once a continue
    task's sessions are deleted, a provider that cannot report a sandbox's profile
    leaves the host with no record, and the relaunch would wait for a selection no
    one can make. Automations always launch on the default, so it is what the host
    was built with unless an admin changed the default since.

    :returns: The default, now accepted for *session_id*, or ``None`` when the
        session or host already has a profile or the provider has no default.
    """
    if catalog is None:
        return None
    if await asyncio.to_thread(catalog.get_session_snapshot, session_id) is not None:
        return None
    if (
        await asyncio.to_thread(
            catalog.get_host_snapshot, host_id, reference_session_id=session_id
        )
        is not None
    ):
        return None
    default = await asyncio.to_thread(catalog.default_selection, provider, user_id=user_id)
    if default is None:
        return None
    await asyncio.to_thread(catalog.bind_session, session_id, default)
    return default
