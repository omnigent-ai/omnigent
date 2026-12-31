"""Admin route for server-wide session sharing and peer messaging.

``GET /v1/sharing`` reports sharing, messaging, and nested agent settings and whether each is
editable here. ``PUT /v1/sharing`` sets any of them (admin only),
persisting an override file in the data dir that the grant gate, session
creation, sibling admission and ``GET /v1/info`` read per request.

Editing a setting is only possible when the server resolves it from its file
(the OSS default — ``create_app(sharing_mode=None, public_sharing=None)``). A
deployment that injects its own resolver — a static value or a callable such as
a Databricks SAFE flag — reports that setting as not editable and rejects
writes to it, since its policy is authoritative elsewhere.
Peer messaging remains limited by the deployment's feature flags.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, StrictBool

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    AuthProvider,
    SharingMode,
    effective_admin,
    local_single_user_enabled,
)
from omnigent.server.routes._auth_helpers import get_user_id
from omnigent.server.sharing_settings import (
    DefaultPublicSessions,
    PublicSharingMaxLevel,
    SiblingSessionDestinations,
    peer_session_messaging_available,
    write_default_public_sessions_override,
    write_peer_session_messaging_override,
    write_public_sharing_max_level_override,
    write_public_sharing_override,
    write_sharing_mode_override,
    write_sibling_session_destinations_override,
)
from omnigent.stores.permission_store import PermissionStore

# The tiers offered to admins, most-permissive first (matches the UI order).
_TIERS: tuple[SharingMode, ...] = (
    SharingMode.ON,
    SharingMode.READ_ONLY,
    SharingMode.RESTRICTED_READ_ONLY,
    SharingMode.OFF,
)


class SetSharingRequest(BaseModel):
    """Body for ``PUT /v1/sharing``.

    Every field is optional so an admin can update each setting
    independently; at least one must be present.
    """

    sharing_mode: str | None = None
    public_sharing: bool | None = None
    public_sharing_max_level: str | None = None
    default_public_sessions: str | None = None
    peer_session_messaging: StrictBool | None = None
    sibling_session_destinations: str | None = None


def sharing_page_editable_flags(state: Any) -> dict[str, bool]:
    """The ``*_editable`` flags ``GET /v1/sharing`` reports for the settings
    the web app's Sharing page shows. Nested agent destinations are left out:
    the Admin > General page edits them."""
    return {
        "editable": bool(getattr(state, "sharing_mode_writable", False)),
        "public_sharing_editable": bool(getattr(state, "public_sharing_writable", False)),
        "public_sharing_max_level_editable": bool(
            getattr(state, "public_sharing_max_level_writable", False)
        ),
        "default_public_sessions_editable": bool(
            getattr(state, "default_public_sessions_writable", False)
        ),
        "peer_session_messaging_editable": peer_session_messaging_available(state.feature_flags)
        and bool(getattr(state, "peer_session_messaging_writable", False)),
    }


def sharing_settings_editable(state: Any) -> bool:
    """Whether an admin can change any setting on the Sharing page here.

    False when the deployment sets every one of them itself. ``GET /v1/info``
    reports it, so the web app offers the Sharing page only where it can
    change something.
    """
    return any(sharing_page_editable_flags(state).values())


def _state_response(request: Request) -> dict[str, Any]:
    """Shape the sharing-settings payload from live ``app.state`` — shared by
    GET and PUT so both reflect any override just written."""
    state = request.app.state
    mode: SharingMode = state.sharing_mode()
    editable = sharing_page_editable_flags(state)
    return {
        "object": "sharing",
        "sharing_mode": mode.value,
        "editable": editable["editable"],
        "options": [tier.value for tier in _TIERS],
        "public_sharing_enabled": bool(state.public_sharing()),
        "public_sharing_editable": editable["public_sharing_editable"],
        "public_sharing_max_level": state.public_sharing_max_level().value,
        "public_sharing_max_level_editable": editable["public_sharing_max_level_editable"],
        "public_sharing_max_level_options": (
            ["read", "edit"]
            if state.public_edit_available and not local_single_user_enabled()
            else ["read"]
        ),
        "default_public_sessions": DefaultPublicSessions.coerce(
            getattr(state, "default_public_sessions", lambda: DefaultPublicSessions.OFF)()
        ).value,
        "default_public_sessions_editable": editable["default_public_sessions_editable"],
        "default_public_sessions_options": [p.value for p in DefaultPublicSessions],
        "peer_session_messaging_enabled": bool(state.peer_session_messaging()),
        "peer_session_messaging_editable": editable["peer_session_messaging_editable"],
        "sibling_session_destinations": state.sibling_session_destinations().value,
        "sibling_session_destinations_editable": bool(
            getattr(state, "sibling_session_destinations_writable", False)
        ),
        "sibling_session_destinations_options": [p.value for p in SiblingSessionDestinations],
    }


async def _require_admin(
    request: Request,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> None:
    """Verify the caller is an admin, mirroring the default-policies gate.

    Single-user mode (no permission store) skips the check. Multi-user mode
    raises 401 if unauthenticated or 403 if the user is not an admin.
    """
    if permission_store is None:
        return
    user_id = get_user_id(request, auth_provider)
    if user_id is None:
        raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
    is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
    if not effective_admin(is_admin):
        raise OmnigentError(
            "Admin privileges required to manage sharing settings",
            code=ErrorCode.FORBIDDEN,
        )


def create_sharing_router(
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the admin sharing router (mounted under ``/v1``)."""
    router = APIRouter()

    @router.get("/sharing")
    async def get_sharing(request: Request) -> dict[str, Any]:
        """Report every setting, whether each is editable here, and the options."""
        await _require_admin(request, auth_provider, permission_store)
        return _state_response(request)

    @router.put("/sharing")
    async def set_sharing(request: Request, body: SetSharingRequest) -> dict[str, Any]:
        """Update sharing and peer-messaging settings (admin only).

        Updates only the fields present in the body; requires at least one.
        Rejects an unknown mode value with 400 (no fail-open coercion — an admin
        setting a value should learn about a typo). Rejects a write to a setting
        the deployment manages itself (not file-backed) with 403.
        """
        await _require_admin(request, auth_provider, permission_store)
        state = request.app.state
        if (
            body.sharing_mode is None
            and body.public_sharing is None
            and body.public_sharing_max_level is None
            and body.default_public_sessions is None
            and body.peer_session_messaging is None
            and body.sibling_session_destinations is None
        ):
            raise OmnigentError(
                "No sharing settings to update.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Validate AND authorize every field before writing any, so a request
        # never persists one setting and then rejects another (a partial apply,
        # reachable when a deployment makes only some settings file-backed).
        mode: SharingMode | None = None
        if body.sharing_mode is not None:
            if not getattr(state, "sharing_mode_writable", False):
                raise OmnigentError(
                    "Sharing mode is managed by this deployment and cannot be changed here.",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                mode = SharingMode(body.sharing_mode.strip().lower())
            except ValueError as exc:
                raise OmnigentError(
                    f"Unknown sharing mode {body.sharing_mode!r}. Expected one of: "
                    + ", ".join(tier.value for tier in _TIERS)
                    + ".",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        if body.public_sharing is not None and not getattr(
            state, "public_sharing_writable", False
        ):
            raise OmnigentError(
                "Public access is managed by this deployment and cannot be changed here.",
                code=ErrorCode.FORBIDDEN,
            )
        public_max: PublicSharingMaxLevel | None = None
        if body.public_sharing_max_level is not None:
            if not getattr(state, "public_sharing_max_level_writable", False):
                raise OmnigentError(
                    "Public permission ceiling is managed by this deployment.",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                public_max = PublicSharingMaxLevel(body.public_sharing_max_level.strip().lower())
            except ValueError as exc:
                raise OmnigentError(
                    "Public permission ceiling must be read or edit.",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            if public_max is PublicSharingMaxLevel.EDIT and (
                not state.public_edit_available or local_single_user_enabled()
            ):
                raise OmnigentError(
                    "Public edit access requires authenticated multi-user access.",
                    code=ErrorCode.FORBIDDEN,
                )
        default_public: DefaultPublicSessions | None = None
        if body.default_public_sessions is not None:
            if not getattr(state, "default_public_sessions_writable", False):
                raise OmnigentError(
                    "Default public sessions is managed by this deployment and cannot be "
                    "changed here.",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                default_public = DefaultPublicSessions(
                    body.default_public_sessions.strip().lower()
                )
            except ValueError as exc:
                raise OmnigentError(
                    f"Unknown default_public_sessions {body.default_public_sessions!r}. "
                    "Expected one of: " + ", ".join(p.value for p in DefaultPublicSessions) + ".",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        if body.peer_session_messaging is not None and not peer_session_messaging_available(
            state.feature_flags
        ):
            raise OmnigentError(
                "Messaging other sessions is disabled by this deployment.",
                code=ErrorCode.FORBIDDEN,
            )
        if body.peer_session_messaging is not None and not getattr(
            state, "peer_session_messaging_writable", False
        ):
            raise OmnigentError(
                "Messaging other sessions is managed by this deployment and cannot be "
                "changed here.",
                code=ErrorCode.FORBIDDEN,
            )
        sibling_destinations: SiblingSessionDestinations | None = None
        if body.sibling_session_destinations is not None:
            if not getattr(state, "sibling_session_destinations_writable", False):
                raise OmnigentError(
                    "Nested agent destinations are managed by this deployment and cannot be "
                    "changed here.",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                sibling_destinations = SiblingSessionDestinations(
                    body.sibling_session_destinations.strip().lower()
                )
            except ValueError as exc:
                raise OmnigentError(
                    "Unknown sibling_session_destinations "
                    f"{body.sibling_session_destinations!r}. Expected one of: "
                    + ", ".join(p.value for p in SiblingSessionDestinations)
                    + ".",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        # All checks passed — apply the writes.
        if mode is not None:
            await asyncio.to_thread(write_sharing_mode_override, mode)
        if body.public_sharing is not None:
            await asyncio.to_thread(write_public_sharing_override, body.public_sharing)
        if public_max is not None:
            await asyncio.to_thread(write_public_sharing_max_level_override, public_max)
        if default_public is not None:
            await asyncio.to_thread(write_default_public_sessions_override, default_public)
        if body.peer_session_messaging is not None:
            await asyncio.to_thread(
                write_peer_session_messaging_override, body.peer_session_messaging
            )
        if sibling_destinations is not None:
            await asyncio.to_thread(
                write_sibling_session_destinations_override, sibling_destinations
            )
        return _state_response(request)

    return router
