"""The route binding a session's Chrome browser to one of its owner's desktop devices.

The desktop app can run Google Chrome on the owner's Mac, signed in as them. The
binding names the one device whose Mac Chrome may run the session's agent browser
actions (see ``browser/action_claim``'s ``mac_chrome`` executor). Only the session's
owner may read or change it, with no admin bypass, and only while the server enables
``desktop_chrome_browser``, read on each request.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import FeatureFlags, desktop_chrome_browser_enabled
from omnigent.server.routes._auth_helpers import is_session_owner, require_access, require_user
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY
from omnigent.stores.permission_store import PermissionStore

DESKTOP_CHROME_BROWSER_TURNED_OFF: Final[str] = (
    "The desktop Chrome browser is turned off on this server."
)

# A desktop's own opaque id, e.g. a UUID it minted on first launch.
DesktopDeviceId = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
]


class ChromeBrowserDesktopBinding(BaseModel):
    """The device a session's Chrome browser is bound to; ``null`` when unbound."""

    device_id: DesktopDeviceId | None = None


def require_desktop_chrome_browser(request: Request) -> None:
    """Answer 404 unless the server enables the desktop Chrome browser, read on each request."""
    flags = getattr(request.app.state, "feature_flags", FeatureFlags())
    if not desktop_chrome_browser_enabled(flags):
        raise OmnigentError(DESKTOP_CHROME_BROWSER_TURNED_OFF, code=ErrorCode.NOT_FOUND)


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
    router = APIRouter(dependencies=[Depends(require_desktop_chrome_browser)])

    async def owned_binding(request: Request, session_id: str) -> str | None:
        user_id = require_user(request, auth_provider)
        await require_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conversation = await asyncio.to_thread(
            conversation_store.get_conversation,
            session_id,
            label_keys=(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,),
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
        return conversation.labels.get(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY)

    @router.get("/sessions/{session_id}/resources/chrome_browser/desktop")
    async def get_chrome_browser_desktop(
        request: Request, session_id: str
    ) -> ChromeBrowserDesktopBinding:
        """The desktop device this session's Chrome browser is bound to, if any."""
        return ChromeBrowserDesktopBinding(device_id=await owned_binding(request, session_id))

    @router.put("/sessions/{session_id}/resources/chrome_browser/desktop")
    async def put_chrome_browser_desktop(
        request: Request, session_id: str, body: ChromeBrowserDesktopBinding
    ) -> ChromeBrowserDesktopBinding:
        """Bind this session's Chrome browser to one desktop device, or unbind it with ``null``."""
        await owned_binding(request, session_id)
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
                {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: body.device_id},
            )
        return body

    return router
