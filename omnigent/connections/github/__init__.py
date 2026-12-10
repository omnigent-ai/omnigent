"""Per-user GitHub App connection store.

A GitHub-typed :class:`~omnigent.connections.ConnectionStore` façade
(``provider="github"``, or ``"github:<host>"`` for a GitHub Enterprise Server
host, so a credential is only ever read back for the host that issued it): it
maps a :class:`GithubConnection` to/from the generic
``(secret, metadata)`` shape so the integration routes, the credential broker,
and the launch path keep a GitHub-typed API. Only server-side code touches it;
token material is encrypted at rest by the underlying store's cipher, so callers
never see ciphertext. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast

from sqlalchemy import String

from omnigent.connections import ConnectionStore
from omnigent.db.db_models import SqlConnection
from omnigent.entities import GithubConnection, ProviderConnection
from omnigent.git_providers.github_host import DEFAULT_HOST, HOST_ENV_VAR
from omnigent.server.github_app import GitHubTokenSet
from omnigent.stores.credential_store.secret_cipher import SecretCipher


def connection_key(host: str) -> str:
    """The stored provider key for connections issued by *host*.

    github.com keeps the original ``"github"`` key. Any other host gets its own,
    so a server never reads a credential another host issued, and a server that
    predates host support never sees one.

    :param host: The configured GitHub host, e.g. ``"ghe.example.com"``.
    :returns: ``"github"`` or e.g. ``"github:ghe.example.com"``.
    :raises ValueError: When the key would not fit the stored column.
    """
    if host == DEFAULT_HOST:
        return GithubConnectionStore._PROVIDER
    key = f"{GithubConnectionStore._PROVIDER}:{host}"
    limit = cast(String, SqlConnection.__table__.c.provider.type).length
    if limit is not None and len(key) > limit:
        room = limit - len(GithubConnectionStore._PROVIDER) - 1
        raise ValueError(
            f"{HOST_ENV_VAR} is too long to store connections under: at most {room} characters"
        )
    return key


class GithubConnectionStore(ConnectionStore[GithubConnection]):
    """GitHub-typed façade over the shared credential store.

    Inherits the uniform ``get`` / ``delete`` / ``list_all`` from
    :class:`ConnectionStore`; adds the GitHub-specific ``upsert`` /
    ``update_tokens`` writes and the row → :class:`GithubConnection` mapping.
    """

    _PROVIDER: ClassVar[str] = "github"

    def __init__(
        self, storage_location: str, secret_cipher: SecretCipher, *, host: str = DEFAULT_HOST
    ) -> None:
        """
        :param host: The GitHub host this server's connection lives on; its
            connections are stored apart from every other host's.
        :raises ValueError: When *host* is too long to key connections by.
        """
        key = connection_key(host)
        super().__init__(storage_location, secret_cipher)
        self._provider = key

    @staticmethod
    def _to_entity(conn: ProviderConnection) -> GithubConnection:
        """Rebuild a :class:`GithubConnection` from a generic connection."""
        secret = conn.secret or {}
        meta = conn.metadata
        return GithubConnection(
            user_id=conn.user_id,
            github_login=str(meta.get("github_login") or ""),
            github_user_id=int(meta.get("github_user_id") or 0),
            access_token=secret.get("access_token") if conn.secret is not None else None,
            refresh_token=secret.get("refresh_token") if conn.secret is not None else None,
            token_expires_at=meta.get("token_expires_at"),
            refresh_token_expires_at=meta.get("refresh_token_expires_at"),
            scopes=str(meta.get("scopes") or ""),
            created_at=conn.created_at,
            updated_at=conn.updated_at,
        )

    @staticmethod
    def _secret(tokens: GitHubTokenSet) -> dict[str, Any]:
        return {"access_token": tokens.access_token, "refresh_token": tokens.refresh_token}

    @staticmethod
    def _metadata(
        tokens: GitHubTokenSet, *, github_login: str, github_user_id: int
    ) -> dict[str, Any]:
        return {
            "github_login": github_login,
            "github_user_id": github_user_id,
            "token_expires_at": tokens.expires_at,
            "refresh_token_expires_at": tokens.refresh_token_expires_at,
            "scopes": tokens.scopes,
        }

    def upsert(
        self,
        user_id: str,
        *,
        github_login: str,
        github_user_id: int,
        tokens: GitHubTokenSet,
    ) -> GithubConnection:
        """Create or replace a user's GitHub connection (idempotent on ``user_id``)."""
        conn = self._store.upsert(
            user_id,
            self._provider,
            secret=self._secret(tokens),
            metadata=self._metadata(
                tokens, github_login=github_login, github_user_id=github_user_id
            ),
        )
        return self._to_entity(conn)

    def update_tokens(self, user_id: str, tokens: GitHubTokenSet) -> None:
        """Persist a refreshed token set, preserving the connected login/id.

        No-op if the connection was removed between read and refresh.
        """
        existing = self._store.get(user_id, self._provider)
        if existing is None:
            return
        meta = dict(existing.metadata)
        meta["token_expires_at"] = tokens.expires_at
        meta["refresh_token_expires_at"] = tokens.refresh_token_expires_at
        if tokens.scopes:
            meta["scopes"] = tokens.scopes
        self._store.update_secret(
            user_id, self._provider, secret=self._secret(tokens), metadata=meta
        )
