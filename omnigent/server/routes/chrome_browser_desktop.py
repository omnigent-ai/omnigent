"""The route binding a session's Chrome browser to one of its owner's desktop devices.

The desktop app can run Google Chrome on the owner's Mac, signed in as them. The
binding names the one device whose Mac Chrome may run the session's agent browser
actions (see ``browser/action_claim``'s ``mac_chrome`` executor). Only the session's
owner may read or change it, with no admin bypass, and only while the server enables
the Chrome browser (``chrome_browser``), read on each request.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from omnigent.chrome_browser_desktop_binding import (
    bound_device_id,
    desktop_binding_generation,
    new_desktop_binding,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import (
    is_session_owner,
    require_access_and_level,
    require_user,
)
from omnigent.server.routes.chrome_browser_setup import require_chrome_browser
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    Conversation,
)
from omnigent.stores.permission_store import PermissionStore

# A desktop's own opaque id, e.g. a UUID it minted on first launch.
DesktopDeviceId = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
]


class ChromeBrowserDesktopBinding(BaseModel):
    """The device a session's Chrome browser is bound to; ``null`` when unbound."""

    device_id: DesktopDeviceId | None = None


class ChromeBrowserDesktopBindRequest(ChromeBrowserDesktopBinding):
    """A bind or unbind of a session's Chrome browser."""

    if_unbound: bool = False
    """Bind only while no device is bound, else 409: the desktop offering its own Mac
    when an action comes, which must not take the session from a device bound since it
    looked. Only the user's explicit choice moves a bound session."""


class ChromeBrowserDesktopBound(ChromeBrowserDesktopBinding):
    """A bind's result: the device and the binding's generation, ``null`` after an unbind."""

    generation: str | None = None
    """Names this one bind, so an action promoted to that device's Mac Chrome runs only
    while the binding is still this one (``browser/action_promote``)."""


def create_chrome_browser_desktop_router(
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """
    Build the router for a session's desktop Chrome binding.

    :param conversation_store: Holds the binding as a server-owned session label.
    :param auth_provider: Authenticates the caller; ``None`` when auth is off.
    :param permission_store: Session grants; ``None`` disables the owner check.
    :returns: An :class:`APIRouter` carrying ``GET`` and ``PUT``.
    """
    router = APIRouter(dependencies=[Depends(require_chrome_browser)])

    async def owned_session(
        request: Request, session_id: str, *, label_keys: tuple[str, ...]
    ) -> Conversation:
        user_id = require_user(request, auth_provider)
        access = await require_access_and_level(
            user_id,
            session_id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
            label_keys=label_keys,
        )
        # The row authorization read; an admin's check reads none, and without
        # permissions there's no check.
        conversation = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id, label_keys=label_keys
        )
        if conversation is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        # Owner access includes admins, but the binding lets a device act as the owner.
        if not await asyncio.to_thread(
            is_session_owner,
            user_id,
            conversation,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise OmnigentError(
                "Only the session's owner can choose the desktop its Chrome browser runs on",
                code=ErrorCode.FORBIDDEN,
            )
        return conversation

    @router.get("/sessions/{session_id}/resources/chrome_browser/desktop")
    async def get_chrome_browser_desktop(
        request: Request, session_id: str
    ) -> ChromeBrowserDesktopBinding:
        """The desktop device this session's Chrome browser is bound to, if any."""
        conversation = await owned_session(
            request, session_id, label_keys=(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
        )
        return ChromeBrowserDesktopBinding(
            device_id=bound_device_id(
                conversation.labels.get(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY)
            )
        )

    @router.put("/sessions/{session_id}/resources/chrome_browser/desktop")
    async def put_chrome_browser_desktop(
        request: Request, session_id: str, body: ChromeBrowserDesktopBindRequest
    ) -> ChromeBrowserDesktopBound:
        """Bind this session's Chrome browser to one desktop device, or unbind it with ``null``.

        With ``if_unbound``, binds only while no device is bound, in one conditional write,
        and answers 409 otherwise.
        """
        await owned_session(request, session_id, label_keys=())
        # The owner picks the device; an agent acting as them could steer its actions away.
        if is_agent_connection(request):
            raise OmnigentError(
                "Agents can't change the desktop a session's Chrome browser runs on",
                code=ErrorCode.FORBIDDEN,
            )
        if body.device_id is None:
            if body.if_unbound:
                raise OmnigentError(
                    "if_unbound needs a device to bind", code=ErrorCode.INVALID_INPUT
                )
            await asyncio.to_thread(
                conversation_store.delete_label,
                session_id,
                CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
            )
            return ChromeBrowserDesktopBound()
        binding = new_desktop_binding(body.device_id)
        if body.if_unbound:
            bound = await asyncio.to_thread(
                conversation_store.replace_label_if,
                session_id,
                CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
                expected=None,
                value=binding,
            )
            if not bound:
                raise OmnigentError(
                    "The session's Chrome browser is already bound to a desktop",
                    code=ErrorCode.CONFLICT,
                )
        else:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: binding},
                # A session deleted since its owner was checked answers 404, not an orphan.
                require_conversation=True,
            )
        return ChromeBrowserDesktopBound(
            device_id=body.device_id, generation=desktop_binding_generation(binding)
        )

    return router
