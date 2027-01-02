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


class ChromeBrowserDesktopBindIfUnbound(BaseModel):
    """The device a desktop binds a session to on its own, only while none is."""

    device_id: DesktopDeviceId


class ChromeBrowserDesktopBound(BaseModel):
    """The device a session's Chrome browser is bound to, and that binding's generation."""

    device_id: DesktopDeviceId
    generation: str
    """Names this one binding, so an action promoted to the device's Mac Chrome runs only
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
        request: Request, session_id: str, body: ChromeBrowserDesktopBinding
    ) -> ChromeBrowserDesktopBinding:
        """Bind this session's Chrome browser to one desktop device, or unbind it with ``null``."""
        await owned_session(request, session_id, label_keys=())
        # The owner picks the device; an agent acting as them could steer its actions away.
        if is_agent_connection(request):
            raise OmnigentError(
                "Agents can't change the desktop a session's Chrome browser runs on",
                code=ErrorCode.FORBIDDEN,
            )
        if body.device_id is None:
            await asyncio.to_thread(
                conversation_store.delete_label,
                session_id,
                CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
            )
        else:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: new_desktop_binding(body.device_id)},
                # A session deleted since its owner was checked answers 404, not an orphan.
                require_conversation=True,
            )
        return body

    @router.post("/sessions/{session_id}/resources/chrome_browser/desktop/bind_if_unbound")
    async def bind_chrome_browser_desktop_if_unbound(
        request: Request, session_id: str, body: ChromeBrowserDesktopBindIfUnbound
    ) -> ChromeBrowserDesktopBound:
        """
        Bind this session's Chrome browser to a device only while no device is bound.

        What a desktop does on its own (offering its Mac's Chrome for an agent's action,
        or opening the session's Chrome tab), which must never move a session the owner
        bound to another device meanwhile; moving one is ``PUT``'s. Its own route, not a
        flag on ``PUT``, so a server without it answers 404 rather than bind regardless.
        A session already bound to the same device answers that binding.

        :returns: The device and the generation of the binding it now has.
        :raises OmnigentError: 403 for anyone but the owner or for an agent, 404 if no
            session exists, 409 when another device is bound.
        """
        await owned_session(request, session_id, label_keys=())
        if is_agent_connection(request):
            raise OmnigentError(
                "Agents can't change the desktop a session's Chrome browser runs on",
                code=ErrorCode.FORBIDDEN,
            )
        binding = new_desktop_binding(body.device_id)
        existing = await asyncio.to_thread(
            conversation_store.set_label_unless_set,
            session_id,
            CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
            binding,
        )
        if existing is not None:
            if bound_device_id(existing) != body.device_id:
                raise OmnigentError(
                    "The session's Chrome browser is bound to another desktop",
                    code=ErrorCode.CONFLICT,
                )
            binding = existing
        generation = desktop_binding_generation(binding)
        if generation is None:
            raise OmnigentError(
                "The session's Chrome browser binding has no generation",
                code=ErrorCode.CONFLICT,
            )
        return ChromeBrowserDesktopBound(device_id=body.device_id, generation=generation)

    return router
