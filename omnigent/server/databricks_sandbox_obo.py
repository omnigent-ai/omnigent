"""Request-bound sandbox delegation for the trusted Databricks Apps entry point only."""

from __future__ import annotations

import asyncio
import threading
import time
from contextvars import Context, ContextVar
from typing import TYPE_CHECKING
from weakref import ref

from starlette.requests import HTTPConnection

from omnigent.server.databricks_app import normalize_workspace_host

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

    from omnigent.server.auth import AuthProvider


_LAUNCH_WINDOW_S = 600


class _Grant:
    """Bound the lifetime even for launch tasks that outlive the response."""

    def __init__(self, owner: str, token: str) -> None:
        self.owner = owner
        self.token = token
        self.deadline = time.monotonic() + _LAUNCH_WINDOW_S
        self.verified = False
        self.lock = threading.Lock()
        weak = ref(self)

        def clear() -> None:
            grant = weak()
            if grant is not None:
                grant.token = ""

        asyncio.get_running_loop().call_later(_LAUNCH_WINDOW_S, clear, context=Context())


class AppsSandboxAuthorization:
    """Bind the Apps proxy's delegated credential to one authenticated request tree."""

    def __init__(self, workspace: str, auth: AuthProvider, enabled: Callable[[], bool]) -> None:
        host = normalize_workspace_host(workspace)
        if not host or host != workspace.rstrip("/"):
            raise ValueError(
                "Apps sandbox authorization requires the app's HTTPS workspace origin"
            )
        self.workspace = host.lower()
        self.auth = auth
        self.enabled = enabled
        self.current: ContextVar[_Grant | None] = ContextVar("sandbox_grant", default=None)

    def middleware(self, app: ASGIApp) -> ASGIApp:
        async def bind(scope: Scope, receive: Receive, send: Send) -> None:
            grant = None
            if scope["type"] in ("http", "websocket") and self.enabled():
                request = HTTPConnection(scope)
                tokens = request.headers.getlist("x-forwarded-access-token")
                owner = self.auth.get_user_id(request)
                if (
                    owner
                    and len(tokens) == 1
                    and tokens[0]
                    and not any(char.isspace() for char in tokens[0])
                ):
                    grant = _Grant(owner, tokens[0])
            previous = self.current.set(grant)
            try:
                await app(scope, receive, send)
            finally:
                self.current.reset(previous)

        return bind

    def resolve(self, owner: str) -> dict[str, object] | None:
        """Only used in a worker thread, never on the ASGI event loop."""
        grant = self.current.get()
        if not grant or owner != grant.owner or not self.enabled():
            return None
        with grant.lock:
            if time.monotonic() >= grant.deadline or not grant.token:
                return None
            if not grant.verified:
                from databricks.sdk import WorkspaceClient
                from databricks.sdk.config import Config
                from databricks.sdk.errors import DatabricksError

                from omnigent.onboarding.sandboxes.databricks_sandbox import _owner_token_strategy

                try:
                    config = Config(
                        host=self.workspace,
                        credentials_strategy=_owner_token_strategy(lambda: grant.token),
                        http_timeout_seconds=10,
                        retry_timeout_seconds=10,
                    )
                    user = WorkspaceClient(config=config).current_user.me()
                except (DatabricksError, OSError, ValueError):
                    return None
                if not user.user_name or user.user_name.casefold() != owner.casefold():
                    return None
                grant.verified = True
            if time.monotonic() >= grant.deadline or not self.enabled():
                return None
            return {"token": grant.token, "workspace_host": self.workspace}
