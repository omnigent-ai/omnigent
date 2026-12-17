"""Per-user harness-login connection store façade.

One instance per harness CLI (``codex`` / ``claude`` / ``antigravity`` /
``copilot``) over the shared credential store. The generic
:class:`~omnigent.entities.ProviderConnection` entity is used directly:
``secret`` carries the decrypted token material (server-side only),
``metadata`` the non-secret tenant/expiry/status fields. See
:mod:`omnigent.server.harness_logins` for payload validation.
"""

from __future__ import annotations

from typing import Any

from omnigent.connections import ConnectionStore
from omnigent.entities import ProviderConnection
from omnigent.stores.credential_store.secret_cipher import SecretCipher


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
