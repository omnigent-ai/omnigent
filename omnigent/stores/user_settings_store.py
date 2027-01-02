"""Per-user settings the server applies on the user's behalf.

Values live in the ``preferences`` table beside the session metadata, so any
deployment with a SQL conversation store has them without extra wiring.
Account deletion already removes a user's ``preferences`` rows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal, cast

import zstandard
from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import insert_preference_row_if_missing, upsert_preference_row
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
from omnigent.util.session_list_cursor import SESSION_LIST_CURSOR_SLOTS
from omnigent.util.session_list_cursor import (
    is_private_session_list_cursor as is_private_session_list_cursor,
)

_logger = logging.getLogger(__name__)

SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY = "session_title_instructions"
DEFAULT_SYSTEM_PROMPT_PREFERENCE_KEY = "default_system_prompt"
SYSTEM_PROMPT_MAX_CHARS = 8_000
MANAGED_MEMORY_PREFERENCE_KEY = "managed_memory_enabled"
CODING_AGENT_MODE_PREFERENCE_KEY = "coding_agent_mode"
CodingAgentMode = Literal["terminal", "sdk"]
CODING_AGENT_MODES = frozenset({"terminal", "sdk"})
# The session the user last made their Main session.
MAIN_SESSION_ID_KEY = "main_session.v1.session_id"
# A stored session id is a short JSON string; readers stop past this.
_MAX_MAIN_SESSION_VALUE_BYTES = 512
_SESSION_LIST_CURSOR_PREFIX = "server.session_list_cursor.v1."
_SESSION_LIST_CURSOR_TTL_SECONDS = 900


def _decode_main_session_id(raw: bytes | str | memoryview | None) -> str | None:
    """Decode a stored Main session id; ``None`` when missing or unreadable."""
    if raw is None:
        return None
    try:
        value = json.loads(decode(raw, max_decoded_bytes=_MAX_MAIN_SESSION_VALUE_BYTES) or "null")
    except (ValueError, TypeError, zstandard.ZstdError):
        return None
    return value if isinstance(value, str) and value else None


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

    def save_session_list_cursors(
        self, *, user_id: str | None, query: str, before: str | None, after: str | None
    ) -> tuple[str | None, str | None]:
        """Keep hidden list positions private in a bounded per-user slot."""
        now = int(time.time())
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        keys = [
            f"{_SESSION_LIST_CURSOR_PREFIX}{slot:02}" for slot in range(SESSION_LIST_CURSOR_SLOTS)
        ]

        def write(session: Session) -> tuple[str | None, str | None]:
            require_active_account(session, user_id)
            lock_key = _SESSION_LIST_CURSOR_PREFIX + "lock"
            insert_preference_row_if_missing(
                session, user_id=preference_user_id, key=lock_key, value="{}"
            )
            session.get(
                SqlPreference,
                (current_workspace_id(), preference_user_id, lock_key),
                with_for_update=True,
            )
            rows = session.execute(
                select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key.in_(keys),
                )
            ).all()
            expiries = {}
            for key, raw in rows:
                try:
                    item = json.loads(decode(raw, max_decoded_bytes=4096) or "null")
                    expiry = item.get("expires") if isinstance(item, dict) else None
                    expiries[key] = expiry if type(expiry) is int else 0
                except (ValueError, TypeError, zstandard.ZstdError):
                    expiries[key] = 0
            slot = min(
                range(SESSION_LIST_CURSOR_SLOTS), key=lambda index: expiries.get(keys[index], 0)
            )
            tokens = {}
            for direction, position in (("before", before), ("after", after)):
                prefix = f"{slot:02x}{secrets.token_hex(9)}"
                tokens[direction] = (
                    prefix + hashlib.sha256(prefix.encode()).hexdigest()[:12] if position else None
                )
            value = json.dumps(
                {
                    "digests": {
                        direction: hashlib.sha256(token.encode()).hexdigest()
                        for direction, token in tokens.items()
                        if token is not None
                    },
                    "query": query,
                    "before": before,
                    "after": after,
                    "expires": now + _SESSION_LIST_CURSOR_TTL_SECONDS,
                },
                separators=(",", ":"),
            )
            upsert_preference_row(session, user_id=preference_user_id, key=keys[slot], value=value)
            return tokens["before"], tokens["after"]

        return run_write_transaction(self._session_immediate, "save_session_list_cursor", write)

    def resolve_session_list_cursor(
        self,
        token: str,
        *,
        user_id: str | None,
        query: str | Callable[[str], str | None],
        direction: str,
        on_match: Callable[[], None] | None = None,
    ) -> str | None:
        """Notify a token digest match before checking its lifetime and gated query."""
        try:
            token = uuid.UUID(token).hex
            slot = int(token[:2], 16)
        except (ValueError, AttributeError):
            return None
        if slot >= SESSION_LIST_CURSOR_SLOTS or direction not in ("before", "after"):
            return None
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("resolve_session_list_cursor") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == _SESSION_LIST_CURSOR_PREFIX + f"{slot:02}",
                )
            )
        if raw is None:
            return None
        try:
            value = json.loads(decode(raw, max_decoded_bytes=4096) or "null")
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("digests"), dict)
                or not isinstance(value["digests"].get(direction), str)
                or not secrets.compare_digest(
                    value["digests"][direction], hashlib.sha256(token.encode()).hexdigest()
                )
            ):
                return None
            if on_match is not None:
                on_match()
            if type(value.get("expires")) is not int or value["expires"] <= int(time.time()):
                return None
            position = value.get(direction)
            if not isinstance(position, str):
                return None
            expected_query = query(position) if callable(query) else query
            return (
                position
                if isinstance(expected_query, str) and value.get("query") == expected_query
                else None
            )
        except (ValueError, TypeError, zstandard.ZstdError):
            return None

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

    def get_coding_agent_mode(self, *, user_id: str | None) -> CodingAgentMode | None:
        """Return the user's saved coding agent mode, or ``None`` when unset or unreadable."""
        value = self._read_text(CODING_AGENT_MODE_PREFERENCE_KEY, 16, user_id=user_id)
        return cast(CodingAgentMode, value) if value in CODING_AGENT_MODES else None

    def save_coding_agent_mode(
        self, mode: CodingAgentMode, *, user_id: str | None
    ) -> CodingAgentMode:
        """Persist the user's coding agent mode, ``"terminal"`` or ``"sdk"``."""
        if mode not in CODING_AGENT_MODES:
            raise ValueError(f"Unknown coding agent mode {mode!r}")
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=CODING_AGENT_MODE_PREFERENCE_KEY,
                value=mode,
            )

        run_write_transaction(self._session_immediate, "save_coding_agent_mode", write)
        return mode

    def settle_coding_agent_mode(
        self, mode: CodingAgentMode, *, user_id: str | None
    ) -> CodingAgentMode:
        """Save ``mode`` only if the user has no choice yet, and return the stored choice."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            insert_preference_row_if_missing(
                session,
                user_id=preference_user_id,
                key=CODING_AGENT_MODE_PREFERENCE_KEY,
                value=mode,
            )

        run_write_transaction(self._session_immediate, "settle_coding_agent_mode", write)
        return self.get_coding_agent_mode(user_id=user_id) or mode

    def _read_text(self, key: str, max_chars: int, *, user_id: str | None) -> str | None:
        """Return the user's stored text under *key*, or ``None`` when unset or unreadable."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session(f"read_{key}") as session:
            # Decode raw bytes here so a malformed value cannot fail in the ORM result processor.
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == key,
                )
            )
        if raw is None:
            return None
        try:
            # UTF-8 needs at most four bytes per character.
            return decode(raw, max_decoded_bytes=max_chars * 4)
        except (ValueError, zstandard.ZstdError):
            _logger.warning("stored %s is unreadable; ignoring it", key)
            return None

    def _save_text(
        self, key: str, text: str | None, max_chars: int, *, user_id: str | None
    ) -> str | None:
        """Store the stripped *text* under *key*, or clear it when blank.

        :raises ValueError: If the stripped text exceeds *max_chars*.
        """
        value = text.strip() if text else ""
        if len(value) > max_chars:
            label = key.replace("_", " ").capitalize()
            raise ValueError(f"{label} can't exceed {max_chars} characters")
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            if value:
                upsert_preference_row(session, user_id=preference_user_id, key=key, value=value)
                return
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == key,
                )
            )

        run_write_transaction(self._session_immediate, f"save_{key}", write)
        return value or None

    def get_session_title_instructions(self, *, user_id: str | None) -> str | None:
        """Return the user's saved title instructions, or ``None`` when unset or invalid."""
        return normalize_session_title_instructions(
            self._read_text(
                SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
                SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
                user_id=user_id,
            ),
            source="saved session title instructions",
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
        return self._save_text(
            SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
            instructions,
            SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
            user_id=user_id,
        )

    def get_default_system_prompt(self, *, user_id: str | None) -> str | None:
        """Return the user's default system prompt, or ``None`` when unset."""
        return self._read_text(
            DEFAULT_SYSTEM_PROMPT_PREFERENCE_KEY, SYSTEM_PROMPT_MAX_CHARS, user_id=user_id
        )

    def save_default_system_prompt(
        self, instructions: str | None, *, user_id: str | None
    ) -> str | None:
        """Save or clear the user's default system prompt; blank clears it."""
        return self._save_text(
            DEFAULT_SYSTEM_PROMPT_PREFERENCE_KEY,
            instructions,
            SYSTEM_PROMPT_MAX_CHARS,
            user_id=user_id,
        )

    def read_main_session(self, *, user_id: str | None) -> str | None:
        """Return the session the user last made their Main session, or ``None``.

        It may since have been archived or deleted; callers check.
        """
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_main_session") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == MAIN_SESSION_ID_KEY,
                )
            )
        return _decode_main_session_id(raw)

    def replace_main_session(
        self, session_id: str, *, expected: str | None, user_id: str | None
    ) -> str | None:
        """Make *session_id* the user's Main session if it is still *expected*.

        The caller decided from *expected* that the previous one may be
        replaced; the swap happens only while the stored id still equals it,
        so two concurrent requests can't both win.

        :returns: ``None`` once stored, or the stored id that differed from
            *expected*, for the caller to decide again.
        """
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> str | None:
            require_active_account(session, user_id)
            insert_preference_row_if_missing(
                session, user_id=preference_user_id, key=MAIN_SESSION_ID_KEY, value="null"
            )
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary))
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == MAIN_SESSION_ID_KEY,
                )
                .with_for_update()
            )
            current = _decode_main_session_id(raw)
            if current != expected:
                return current
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=MAIN_SESSION_ID_KEY,
                value=json.dumps(session_id),
            )
            return None

        return run_write_transaction(self._session_immediate, "replace_main_session", write)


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
