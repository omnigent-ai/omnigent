"""Authorization for provider-backed voice operations."""

from __future__ import annotations

from typing import Any

from fastapi import Request

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    RESERVED_USER_LOCAL,
    AuthProvider,
    authentication_requires_identity,
    local_single_user_enabled,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.voice import VoiceServerConfig
from omnigent.server.voice_stt import VoiceProviderError
from omnigent.stores.user_settings_store import UserSettingsStore


def is_single_voice_user(auth_provider: AuthProvider | None, user_id: str | None) -> bool:
    if current_workspace_id() != DEFAULT_WORKSPACE_ID:
        return False
    if auth_provider is None:
        return local_single_user_enabled()
    return user_id == RESERVED_USER_LOCAL and not authentication_requires_identity(auth_provider)


def resolve_voice_user_id(
    auth_provider: AuthProvider | None, raw_user_id: str | None
) -> str | None:
    """Resolve the effective voice user ID for a request or WebSocket.

    When *auth_provider* is ``None``, returns :data:`RESERVED_USER_LOCAL` if and
    only if local single-user mode is active in the default workspace; otherwise
    returns ``None`` so callers fail closed.
    """
    if raw_user_id:
        return raw_user_id
    if auth_provider is None and is_single_voice_user(None, None):
        return RESERVED_USER_LOCAL
    return None


def require_voice_user(request: Request, auth_provider: AuthProvider | None) -> tuple[str, bool]:
    """Require an authenticated identity (or local single-user) for voice routes."""
    raw_user_id = require_user(request, auth_provider)
    user_id = resolve_voice_user_id(auth_provider, raw_user_id)
    if not user_id:
        raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
    return user_id, is_single_voice_user(auth_provider, user_id)


def authorized_cloud_settings(
    config: VoiceServerConfig,
    provider: str,
    *,
    named_profile: bool,
    single_user: bool,
    user_id: str | None,
    store: UserSettingsStore | None,
) -> dict[str, Any]:
    cloud = config.cloud_provider(provider)
    if not config.allow_cloud or (
        not named_profile and not config.custom_cloud_allowed(single_user)
    ):
        raise VoiceProviderError("cloud_disabled", "Cloud voice is unavailable on this server.")
    if not cloud or not cloud.enabled:
        raise VoiceProviderError("provider_disabled", "The voice provider is disabled.")
    effective_user_id = user_id or (RESERVED_USER_LOCAL if single_user else None)
    if not effective_user_id:
        raise VoiceProviderError("identity_required", "Sign in to use cloud voice.")
    if store is None:
        raise VoiceProviderError("settings_unavailable", "Voice settings storage is unavailable.")
    settings = store.get_voice_settings(user_id=effective_user_id)
    if not settings["cloud_opt_in"]:
        raise VoiceProviderError(
            "cloud_disabled", "Enable cloud voice in Settings to use this provider."
        )
    return settings
