"""Per-user Jira, Linear and PagerDuty connections: one row shape, one store per provider."""

from __future__ import annotations

from typing import ClassVar

from omnigent.connections import ConnectionStore
from omnigent.entities import ProviderConnection, SourceConnection


class SourceConnectionStore(ConnectionStore[SourceConnection]):
    """A :class:`ConnectionStore` keeping an account's id, instance, site and token."""

    @staticmethod
    def _to_entity(conn: ProviderConnection) -> SourceConnection:
        meta = conn.metadata
        return SourceConnection(
            user_id=conn.user_id,
            account_id=str(meta.get("account_id") or ""),
            instance=str(meta.get("instance") or ""),
            site_url=str(meta.get("site_url") or ""),
            access_token=(conn.secret or {}).get("access_token"),
            token_expires_at=meta.get("token_expires_at"),
        )

    def upsert(
        self,
        user_id: str,
        *,
        account_id: str,
        instance: str,
        access_token: str,
        site_url: str = "",
        token_expires_at: int | None = None,
    ) -> SourceConnection:
        """Create or replace a user's connection (idempotent on ``user_id``)."""
        conn = self._store.upsert(
            user_id,
            self._PROVIDER,
            secret={"access_token": access_token},
            metadata={
                "account_id": account_id,
                "instance": instance,
                "site_url": site_url,
                "token_expires_at": token_expires_at,
            },
        )
        return self._to_entity(conn)


class JiraConnectionStore(SourceConnectionStore):
    _PROVIDER: ClassVar[str] = "jira"


class LinearConnectionStore(SourceConnectionStore):
    _PROVIDER: ClassVar[str] = "linear"


class PagerDutyConnectionStore(SourceConnectionStore):
    _PROVIDER: ClassVar[str] = "pagerduty"
