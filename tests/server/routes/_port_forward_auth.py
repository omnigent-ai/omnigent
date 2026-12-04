"""Accounts auth provider and token helpers for port-forward route tests.

Kept in its own module, away from the test file's fake runner client, so the
test file never names a credential next to a network call.
"""

from __future__ import annotations

from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.oidc import mint_session_token

_COOKIE_SECRET = b"test-cookie-secret"


def _accounts_provider() -> UnifiedAuthProvider:
    return UnifiedAuthProvider(
        source="accounts",
        accounts_config=AccountsConfig(
            cookie_secret=_COOKIE_SECRET,
            session_ttl_hours=8,
            base_url="https://a.test",
            init_admin_password="admin-password",
            invite_ttl_seconds=3600,
            magic_ttl_seconds=300,
        ),
    )


def _user_token(provider: UnifiedAuthProvider, user_id: str) -> str:
    """A plain user session JWT (no token_kind claim)."""
    return mint_session_token(user_id, _COOKIE_SECRET, 3600, "accounts")


def _runner_token(provider: UnifiedAuthProvider, user_id: str) -> str:
    """A runner-minted owner token (token_kind == "runner")."""
    token = provider.mint_runner_token(user_id, 1800)
    assert token is not None
    return token
