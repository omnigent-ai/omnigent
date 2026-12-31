"""Each user's Main session (``/v1/main-session``).

A user has at most one Main session, which they create from the web's setup
page: the client creates an ordinary session, then names it here. Archiving or
deleting it frees the slot. Every route returns 404 when the deployment does
not offer the feature.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import StatementError

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import is_root_owner, require_user
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.conversation_store import ConversationPlacement
from omnigent.stores.user_settings_store import UserSettingsStore
from omnigent.util.uuid import InvalidUuidError, normalize_uuid

# Concurrent requests that each moved the stored id before this one gives up.
_MAX_REPLACE_ATTEMPTS = 3


class MainSessionState(BaseModel):
    """The caller's Main session.

    :param session_id: The caller's Main session, or ``None`` when they have
        none: never created, archived, or deleted.
    """

    session_id: str | None


class MainSessionChoice(BaseModel):
    """Body naming the caller's new Main session."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=128)


def create_main_session_router(
    store: UserSettingsStore,
    conversation_store: ConversationStore,
    *,
    offered: Callable[[], bool],
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the Main session router (mounted under ``/v1``).

    :param store: Where each user's Main session id is stored.
    :param conversation_store: Reads the sessions those ids name.
    :param offered: Whether the deployment offers the feature to this request's caller.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    :param permission_store: Answers ownership checks; ``None`` when permissions are off.
    """

    def require_offered() -> None:
        if not offered():
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_offered)])

    def _usable(user_id: str | None, session_id: str) -> ConversationPlacement | None:
        """The caller's own, unarchived, top-level session *session_id*, or ``None``.

        A side chat isn't one: the sidebar lists it under its source. Reads only where the
        session sits, never its session state.
        """
        placement = conversation_store.get_conversation_placement(session_id)
        if (
            placement is None
            or placement.archived
            or placement.parent_conversation_id is not None
            or placement.side_chat
        ):
            return None
        owned = is_root_owner(
            user_id,
            placement.root_conversation_id,
            auth_provider=auth_provider,
            permission_store=permission_store,
        )
        return placement if owned else None

    def _state(user_id: str | None) -> MainSessionState:
        session_id = store.read_main_session(user_id=user_id)
        if session_id is not None and _usable(user_id, session_id) is None:
            session_id = None
        return MainSessionState(session_id=session_id)

    def _choose(user_id: str | None, session_id: str) -> MainSessionState:
        # The store decides what a session id looks like. A malformed one is refused here: the
        # server's 404 for it would read as "Main isn't offered".
        try:
            chosen = _usable(user_id, session_id)
        except StatementError as error:
            if not isinstance(error.orig, InvalidUuidError):
                raise
            chosen = None
        if chosen is None:
            raise OmnigentError(
                "Only your own open top-level session can be your Main session",
                code=ErrorCode.INVALID_INPUT,
            )
        expected = store.read_main_session(user_id=user_id)
        for _ in range(_MAX_REPLACE_ATTEMPTS):
            if (
                expected is not None
                and normalize_uuid(expected) != normalize_uuid(chosen.id)
                and _usable(user_id, expected) is not None
            ):
                raise OmnigentError(
                    "You already have a Main session; archive it to make another",
                    code=ErrorCode.CONFLICT,
                )
            moved = store.replace_main_session(chosen.id, expected=expected, user_id=user_id)
            if moved is None:
                return MainSessionState(session_id=chosen.id)
            expected = moved
        raise OmnigentError(
            "Your Main session changed during the request; try again",
            code=ErrorCode.CONFLICT,
        )

    @router.get("/main-session", response_model=MainSessionState)
    async def read_main_session(request: Request) -> MainSessionState:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(_state, user_id)

    @router.put("/main-session", response_model=MainSessionState)
    async def choose_main_session(request: Request, body: MainSessionChoice) -> MainSessionState:
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(_choose, user_id, body.session_id)

    return router
