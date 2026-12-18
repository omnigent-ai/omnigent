"""Per-user harness-login connection store façade.

One instance per harness CLI (``codex`` / ``claude`` / ``antigravity`` /
``copilot``) over the shared credential store. The generic
:class:`~omnigent.entities.ProviderConnection` entity is used directly:
``secret`` carries the decrypted token material (server-side only),
``metadata`` the non-secret tenant/expiry/status fields. See
:mod:`omnigent.server.harness_logins` for payload validation and the
refresh coordination built on the store's lease primitives.
"""

from __future__ import annotations

from typing import Any

from omnigent.connections import ConnectionStore
from omnigent.entities import ProviderConnection
from omnigent.stores.credential_store.secret_cipher import SecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import RefreshLease


class HarnessLoginConnectionStore(ConnectionStore[ProviderConnection]):
    """Harness-login façade; ``provider`` is the CLI name."""

    def __init__(
        self, storage_location: str, secret_cipher: SecretCipher, *, provider: str
    ) -> None:
        super().__init__(storage_location, secret_cipher)
        self._PROVIDER = provider  # type: ignore[misc]

    @staticmethod
    def _to_entity(conn: ProviderConnection) -> ProviderConnection:
        return conn

    def upsert(
        self, user_id: str, *, secret: dict[str, Any], metadata: dict[str, Any]
    ) -> ProviderConnection:
        """Create or replace the user's harness-login connection."""
        return self._store.upsert(user_id, self._PROVIDER, secret=secret, metadata=metadata)

    def acquire_refresh_lease(
        self, user_id: str, *, owner: str, ttl_seconds: int, now: int | None = None
    ) -> RefreshLease | None:
        """Take this connection's refresh lease, or ``None`` when held."""
        return self._store.acquire_refresh_lease(
            user_id, self._PROVIDER, owner=owner, ttl_seconds=ttl_seconds, now=now
        )

    def write_refreshed(
        self,
        user_id: str,
        *,
        lease: RefreshLease,
        secret: dict[str, Any],
        metadata: dict[str, Any],
    ) -> bool:
        """Persist a refreshed secret under *lease*; ``False`` when fenced."""
        return self._store.write_refreshed_secret(
            user_id, self._PROVIDER, lease=lease, secret=secret, metadata=metadata
        )

    def write_refresh_metadata(
        self, user_id: str, *, lease: RefreshLease, metadata: dict[str, Any]
    ) -> bool:
        """Persist metadata (failure status) under *lease*; ``False`` when fenced."""
        return self._store.write_refresh_metadata(
            user_id, self._PROVIDER, lease=lease, metadata=metadata
        )

    def release_refresh_lease(self, user_id: str, *, lease: RefreshLease) -> bool:
        """Release *lease* without writing; ``False`` when already fenced."""
        return self._store.release_refresh_lease(user_id, self._PROVIDER, lease=lease)
