"""Per-user settings the server applies on the user's behalf.

Values live in the ``preferences`` table beside the session metadata, so any
deployment with a SQL conversation store has them without extra wiring.
Account deletion already removes a user's ``preferences`` rows.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import zstandard
from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import lock_preference_value, upsert_preference_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.server_config import (
    SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
    normalize_session_title_instructions,
)
from omnigent.server.voice import (
    VoiceServerConfig,
    default_voice_settings,
    load_voice_config,
    normalize_voice_settings,
)

_logger = logging.getLogger(__name__)

SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY = "session_title_instructions"
MANAGED_MEMORY_PREFERENCE_KEY = "managed_memory_enabled"
VOICE_SETTINGS_PREFERENCE_KEY = "voice_settings"
# UTF-8 needs at most four bytes per character.
_MAX_DECODED_BYTES = SESSION_TITLE_INSTRUCTIONS_MAX_CHARS * 4
_MAX_VOICE_SETTINGS_BYTES = 16_000


class UserSettingsStore:
    """Read and write one user's server-applied settings.

    ``user_id=None`` is single-user mode and maps to the reserved ``local``
    namespace, matching the other per-user preference readers.
    """

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: SQLAlchemy database URI of the Omnigent DB,
            e.g. ``"sqlite:///chat.db"``.
        """
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.user_settings_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.user_settings_store", immediate=True
        )

    def get_managed_memory_enabled(self, *, user_id: str | None, strict: bool = False) -> bool:
        """Return the workspace user's choice; an unset preference stays enabled."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_managed_memory_enabled") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == MANAGED_MEMORY_PREFERENCE_KEY,
                )
            )
        if raw is None:
            return True
        # Unexpected stored values must not silently re-enable memory.
        try:
            value = decode(raw, max_decoded_bytes=16)
            if value not in ("true", "false"):
                raise ValueError("Invalid managed memory preference")
            return value == "true"
        except (ValueError, zstandard.ZstdError):
            _logger.warning("Stored managed memory preference is unreadable; disabling memory")
            if strict:
                raise
            return False

    def save_managed_memory_enabled(self, enabled: bool, *, user_id: str | None) -> bool:
        """Persist the authenticated user's choice without changing session settings."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=MANAGED_MEMORY_PREFERENCE_KEY,
                value="true" if enabled else "false",
            )

        run_write_transaction(self._session_immediate, "save_managed_memory_enabled", write)
        return enabled

    def get_session_title_instructions(self, *, user_id: str | None) -> str | None:
        """Return the user's saved title instructions, or ``None`` when unset or invalid."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_session_title_instructions") as session:
            # Decode raw bytes here so a malformed value cannot fail in the ORM result processor.
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
                )
            )
        if raw is None:
            return None
        try:
            value = decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
        except (ValueError, zstandard.ZstdError):
            _logger.warning("stored session title instructions are unreadable — ignoring them")
            return None
        return normalize_session_title_instructions(
            value, source="saved session title instructions"
        )

    def save_session_title_instructions(
        self, instructions: str | None, *, user_id: str | None
    ) -> str | None:
        """Save or clear the user's title instructions.

        :param instructions: New instructions; ``None`` or blank clears them.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The stored, stripped instructions, or ``None`` when cleared.
        :raises ValueError: If the instructions exceed the character limit.
        """
        value = instructions.strip() if instructions else ""
        if len(value) > SESSION_TITLE_INSTRUCTIONS_MAX_CHARS:
            limit = SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
            raise ValueError(f"Session title instructions exceed {limit} characters")
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            if value:
                upsert_preference_row(
                    session,
                    user_id=preference_user_id,
                    key=SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
                    value=value,
                )
                return
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
                )
            )

        run_write_transaction(self._session_immediate, "save_session_title_instructions", write)
        return value or None

    def get_voice_settings(
        self, *, user_id: str | None, config: VoiceServerConfig | None = None
    ) -> dict[str, Any]:
        """Return the user's saved non-secret voice settings, or defaults when unset."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_voice_settings") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == VOICE_SETTINGS_PREFERENCE_KEY,
                )
            )
        return _decode_voice_settings(raw, config)

    def save_voice_settings(
        self,
        settings: dict[str, Any],
        *,
        user_id: str | None,
        config: VoiceServerConfig | None = None,
    ) -> dict[str, Any]:
        """Merge the edited fields into the caller's current settings."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        if config is None:
            config = load_voice_config()
        initial = "{}"

        def write(session: Session) -> dict[str, Any]:
            require_active_account(session, user_id)
            raw = lock_preference_value(
                session,
                user_id=preference_user_id,
                key=VOICE_SETTINGS_PREFERENCE_KEY,
                initial=initial,
            )
            merged = _decode_voice_settings(raw, config) | settings
            for role_key, role_attr in (("stt", "transcription"), ("tts", "synthesis")):
                profile_key = f"{role_key}_profile"
                provider_key = f"{role_key}_provider"
                if profile_key not in settings and provider_key not in settings:
                    continue
                profile_id = merged.get(profile_key)
                if isinstance(profile_id, str):
                    profile_id = profile_id.strip()
                if profile_id == "custom":
                    continue
                profile = config.profiles.get(profile_id) if isinstance(profile_id, str) else None
                role = getattr(profile, role_attr, None)
                if role is None:
                    if profile_key in settings:
                        raise ValueError(f"Unknown {role_attr} profile.")
                    continue
                if (
                    provider_key in settings
                    and isinstance(settings[provider_key], str)
                    and settings[provider_key].strip().lower() != role.provider
                ):
                    raise ValueError(f"The selected {role_attr} profile uses another provider.")
                if profile_key in settings:
                    merged[provider_key] = role.provider
            if "conversation_profile" in settings:
                conv_profile_id = merged.get("conversation_profile")
                if isinstance(conv_profile_id, str):
                    conv_profile_id = conv_profile_id.strip()
                if conv_profile_id != "custom":
                    conv_profile = (
                        config.profiles.get(conv_profile_id)
                        if isinstance(conv_profile_id, str)
                        else None
                    )
                    if conv_profile is None or conv_profile.conversation is None:
                        raise ValueError("Unknown conversation profile.")
            normalized = normalize_voice_settings(merged)
            encoded = json.dumps(normalized, sort_keys=True)
            if len(encoded.encode("utf-8")) > _MAX_VOICE_SETTINGS_BYTES:
                raise ValueError("Voice settings payload exceeds size limit")
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=VOICE_SETTINGS_PREFERENCE_KEY,
                value=encoded,
            )
            return normalized

        return run_write_transaction(self._session_immediate, "save_voice_settings", write)


def _decode_voice_settings(raw: bytes | None, config: VoiceServerConfig | None) -> dict[str, Any]:
    try:
        decoded = decode(raw, max_decoded_bytes=_MAX_VOICE_SETTINGS_BYTES)
        if decoded is not None:
            parsed = json.loads(decoded)
            if isinstance(parsed, dict) and parsed:
                return normalize_voice_settings(parsed)
    except (ValueError, zstandard.ZstdError):
        _logger.warning("stored voice settings are unreadable")
    return default_voice_settings(config)


# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, UserSettingsStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return set(_stores)


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the matching store, optionally checking it before removing it."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


def open_user_settings_store(conversation_store: object) -> UserSettingsStore | None:
    """Return the settings store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; settings live
        in the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = UserSettingsStore(location)
            except Exception:
                _logger.warning("User settings storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store


def session_owner_title_instructions(
    store: UserSettingsStore,
    conversation_store: Any,
    *,
    single_user: bool,
) -> Callable[[str], str | None]:
    """Build a resolver from a session id to its owner's title instructions.

    :param store: Where the owner's settings live.
    :param conversation_store: Answers ``get_session_owner`` for the session.
    :param single_user: Whether the server runs without authentication; then
        every session belongs to the local user.
    :returns: A callable that returns ``None`` when the owner is unknown or
        has saved no instructions.
    """

    def resolve(session_id: str) -> str | None:
        if single_user:
            return store.get_session_title_instructions(user_id=None)
        owner = conversation_store.get_session_owner(session_id, owner_only=True)
        if owner is None:
            return None
        return store.get_session_title_instructions(user_id=owner)

    return resolve
