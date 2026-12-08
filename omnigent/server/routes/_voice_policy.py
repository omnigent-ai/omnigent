"""Authorization for provider-backed voice operations."""

from __future__ import annotations

from typing import Any

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id
from omnigent.server.auth import (
    RESERVED_USER_LOCAL,
    AuthProvider,
    authentication_requires_identity,
    local_single_user_enabled,
)
from omnigent.server.voice import VoiceServerConfig
from omnigent.server.voice_stt import VoiceProviderError
from omnigent.stores.user_settings_store import UserSettingsStore


def is_single_voice_user(auth_provider: AuthProvider | None, user_id: str | None) -> bool:
    if current_workspace_id() != DEFAULT_WORKSPACE_ID:
        return False
    if auth_provider is None:
        return local_single_user_enabled()
    return user_id == RESERVED_USER_LOCAL and not authentication_requires_identity(auth_provider)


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
    if not user_id:
        raise VoiceProviderError("identity_required", "Sign in to use cloud voice.")
    if store is None:
        raise VoiceProviderError("settings_unavailable", "Voice settings storage is unavailable.")
    settings = store.get_voice_settings(user_id=user_id)
    if not settings["cloud_opt_in"]:
        raise VoiceProviderError(
            "cloud_disabled", "Enable cloud voice in Settings to use this provider."
        )
    return settings
