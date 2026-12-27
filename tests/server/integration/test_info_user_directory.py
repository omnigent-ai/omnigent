"""``/v1/info``'s ``user_directory_available`` on a real ``create_app`` per sign-in mode.

The web app offers Members only where ``GET /auth/users`` is mounted, so the
field must be true exactly where the built-in auth routes are: accounts and
OIDC. Header mode and a custom provider get no ``/auth`` routes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.planes.routes import iter_effective_routes
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider
from omnigent.server.oidc import OIDCConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

pytestmark = pytest.mark.asyncio

Mode = Literal["accounts", "oidc", "header", "custom", "custom_with_login_url"]


class _CustomAuthProvider(AuthProvider):
    """An embedder's own provider, which gets no built-in ``/auth`` routes."""

    def __init__(self, login_url: str | None) -> None:
        self.login_url = login_url

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return "custom@example.com"


def _provider(mode: Mode) -> tuple[AuthProvider, bool]:
    """The provider for ``mode``, and whether it needs an account store."""
    if mode == "accounts":
        config = AccountsConfig(
            cookie_secret=bytes.fromhex("cc" * 32),
            session_ttl_hours=8,
            base_url="https://omni.example",
            init_admin_password=None,
            invite_ttl_seconds=3600,
            magic_ttl_seconds=300,
        )
        return UnifiedAuthProvider(source="accounts", accounts_config=config), True
    if mode == "oidc":
        config = OIDCConfig(
            issuer="https://accounts.google.com",
            client_id="cid",
            client_secret="secret",
            redirect_uri="https://omni.example/auth/callback",
            cookie_secret=bytes.fromhex("bb" * 32),
            scopes="openid email profile",
            session_ttl_hours=8,
            logout_redirect_uri=None,
            allowed_domains=None,
            provider_type="oidc",
            authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            token_endpoint="https://oauth2.googleapis.com/token",
            jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            userinfo_endpoint=None,
            allow_invites=False,
        )
        return UnifiedAuthProvider(source="oidc", oidc_config=config), False
    if mode == "header":
        return UnifiedAuthProvider(source="header", local_single_user=False), False
    if mode == "custom":
        return _CustomAuthProvider(login_url=None), False
    return _CustomAuthProvider(login_url="/custom/login"), False


def _app(db_uri: str, tmp_path: Path, mode: Mode) -> FastAPI:
    provider, needs_account_store = _provider(mode)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=provider,
        account_store=SqlAlchemyAccountStore(db_uri) if needs_account_store else None,
    )


@pytest.mark.parametrize(
    ("mode", "available"),
    [
        ("accounts", True),
        ("oidc", True),
        ("header", False),
        ("custom", False),
        ("custom_with_login_url", False),
    ],
)
async def test_info_reports_user_directory_where_auth_users_is_mounted(
    runtime_init: None, db_uri: str, tmp_path: Path, mode: Mode, available: bool
) -> None:
    app = _app(db_uri, tmp_path, mode)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        info = await client.get("/v1/info", headers={"Cookie": ""})

    assert info.status_code == 200, info.text
    assert info.json()["user_directory_available"] is available
    # The field follows the route the Members page reads, not the sign-in mode's name.
    paths = {route.path for route in iter_effective_routes(app.routes)}
    assert ("/auth/users" in paths) is available
