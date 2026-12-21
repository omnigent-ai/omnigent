"""Provider-agnostic per-user integration credential store.

Backs every "Connect …" integration (GitHub App today, MCP connectors later):
one encrypted secret blob + non-secret metadata per
``(workspace_id, user_id, provider, account_id)``. The secret material is the
only thing encrypted (via a :class:`~omnigent.stores.credential_store.secret_cipher.SecretCipher`);
it is the sole place ciphertext ⇄ plaintext crosses, so callers work with plain
:class:`~omnigent.entities.ProviderConnection` entities. Provider-specific
typed façades (e.g. :class:`~omnigent.connections.github.GithubConnectionStore`)
sit on top of this. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import Row, delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlConnection, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import ProviderConnection
from omnigent.stores.credential_store.secret_cipher import SecretCipher, SecretTooLargeError

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RefreshLease:
    """One replica's exclusive right to refresh a connection's credential.

    ``generation`` is the fencing token: it increases on every acquisition
    and reconnect, and write-backs must present the (generation, owner)
    pair they acquired under, so a refresher that lost its lease (expiry
    takeover, reconnect, disconnect) cannot overwrite newer state.
    """

    owner: str
    generation: int
    expires_at: int


_SELECT_CONNECTION_METADATA = select(
    SqlConnection.user_id,
    SqlConnection.provider,
    SqlConnection.account_id,
    SqlConnection.metadata_json,
    SqlConnection.created_at,
    SqlConnection.updated_at,
)


def _check_encrypted_size(secret_enc: str, dialect_name: str) -> None:
    """Keep the full cipher envelope within MySQL TEXT's byte capacity."""
    if dialect_name in {"mysql", "mariadb"} and len(secret_enc.encode("utf-8")) > 65_535:
        raise SecretTooLargeError(
            "Encrypted credential exceeds the storage limit of 65535 bytes. "
            "Ask your provider for a smaller credential."
        )


def _enc_context(
    workspace_id: int, user_id: str, provider: str, account_id: str
) -> dict[str, str]:
    """The row's identity, passed to the cipher so each row encrypts under its
    own derived key (per-user encryption). Decryption must use the same
    identity, so it is always taken from the row being read."""
    return {
        "workspace_id": str(workspace_id),
        "user_id": user_id,
        "provider": provider,
        "account_id": account_id,
    }


def _safe_json_obj(raw: str | None) -> dict[str, Any] | None:
    """Parse a JSON object column, returning ``None`` on empty/corrupt/non-object
    data instead of raising.

    The vend path is deliberately soft-fail: :meth:`SecretCipher.decrypt`
    already degrades a wrong key to ``None`` (⇒ reconnect), so the JSON parse
    that immediately follows must not re-introduce a 500 on a truncated or
    malformed column.
    """
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class CredentialStore:
    """SQLAlchemy-backed persistence for per-user integration credentials.

    :param storage_location: SQLAlchemy database URI (shares the pool with the
        other stores via :func:`get_or_create_engine`).
    :param secret_cipher: Cipher for the secret blob at rest.
    """

    def __init__(self, storage_location: str, secret_cipher: SecretCipher) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.credential_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.credential_store",
            immediate=True,
        )
        self._cipher = secret_cipher

    def _build_entity(
        self, row: SqlConnection | Row[Any], secret: dict[str, Any] | None
    ) -> ProviderConnection:
        """Build an entity from a row and an already-resolved *secret*.

        Metadata is parsed soft-fail (a corrupt column reads as ``{}`` rather
        than 500-ing the caller).
        """
        return ProviderConnection(
            user_id=row.user_id,
            provider=row.provider,
            account_id=row.account_id,
            secret=secret,
            metadata=_safe_json_obj(row.metadata_json) or {},
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    def _to_entity(
        self, row: SqlConnection | Row[Any], *, with_secret: bool
    ) -> ProviderConnection:
        """Convert a stored row to an entity, optionally decrypting the secret."""
        secret: dict[str, Any] | None = None
        if with_secret:
            context = _enc_context(row.workspace_id, row.user_id, row.provider, row.account_id)
            plaintext = self._cipher.decrypt(row.secret_enc, context=context)
            # ``None`` (wrong key/context or corrupt) degrades to "reconnect",
            # not a 500; the JSON parse is soft-fail for the same reason.
            secret = _safe_json_obj(plaintext) if plaintext is not None else None
        return self._build_entity(row, secret)

    def upsert(
        self,
        user_id: str,
        provider: str,
        *,
        secret: dict[str, Any],
        metadata: dict[str, Any],
        account_id: str = "",
    ) -> ProviderConnection:
        """Create or replace a user's connection for *provider*.

        Idempotent on ``(user_id, provider, account_id)``: reconnecting
        overwrites the secret and metadata in place, preserving ``created_at``.
        Concurrency-safe — two simultaneous connects (a double-clicked
        "Connect") don't 500 on a primary-key violation; the loser retries as an
        update.
        """
        now = now_epoch()
        workspace_id = current_workspace_id()
        pk = (workspace_id, user_id, provider, account_id)
        context = _enc_context(workspace_id, user_id, provider, account_id)
        secret_enc = self._cipher.encrypt(json.dumps(secret), context=context)
        _check_encrypted_size(secret_enc, self._engine.dialect.name)
        metadata_json = json.dumps(metadata)

        def _apply(session: Session, row: SqlConnection | None) -> SqlConnection:
            if row is None:
                row = SqlConnection(
                    user_id=user_id,
                    provider=provider,
                    account_id=account_id,
                    secret_enc=secret_enc,
                    metadata_json=metadata_json,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.secret_enc = secret_enc
                row.metadata_json = metadata_json
                row.updated_at = now
                # A reconnect fences any in-flight refresh of the old secret.
                row.refresh_generation = (row.refresh_generation or 0) + 1
                row.refresh_lease_owner = None
                row.refresh_lease_expires_at = None
            return row

        def initial_write(session: Session) -> ProviderConnection:
            require_active_account(session, user_id)
            row = _apply(session, session.get(SqlConnection, pk))
            session.flush()
            return self._build_entity(row, secret)

        try:
            return run_write_transaction(self._session_immediate, "upsert", initial_write)
        except IntegrityError:
            # A concurrent reconnect inserted the same PK between our get and
            # flush. Retry as an update in a fresh managed transaction.
            pass

        def conflict_write(session: Session) -> ProviderConnection:
            require_active_account(session, user_id)
            row = _apply(session, session.get(SqlConnection, pk))
            session.flush()
            return self._build_entity(row, secret)

        return run_write_transaction(self._session_immediate, "upsert_retry", conflict_write)

    def update_secret(
        self,
        user_id: str,
        provider: str,
        *,
        secret: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        account_id: str = "",
    ) -> bool:
        """Persist a refreshed secret (and optional metadata) for an existing row.

        Returns ``True`` when a row was updated, ``False`` when the connection
        was removed between read and refresh. The caller must not treat
        ``False`` as success: providers that rotate refresh tokens (GitHub does)
        have already spent the old one, so a silently-dropped refresh wedges the
        user until they reconnect — worth surfacing, not swallowing.
        """
        workspace_id = current_workspace_id()
        context = _enc_context(workspace_id, user_id, provider, account_id)
        secret_enc = self._cipher.encrypt(json.dumps(secret), context=context)
        _check_encrypted_size(secret_enc, self._engine.dialect.name)
        metadata_json = json.dumps(metadata) if metadata is not None else None
        updated_at = now_epoch()

        def write(session: Session) -> bool:
            require_active_account(session, user_id)
            row = session.get(SqlConnection, (workspace_id, user_id, provider, account_id))
            if row is None:
                return False
            row.secret_enc = secret_enc
            if metadata_json is not None:
                row.metadata_json = metadata_json
            row.updated_at = updated_at
            return True

        updated = run_write_transaction(self._session_immediate, "update_secret", write)
        if not updated:
            _logger.warning(
                "credential_store: update_secret found no %s connection for the user "
                "(removed mid-refresh); the refreshed secret was discarded",
                provider,
            )
        return updated

    def acquire_refresh_lease(
        self,
        user_id: str,
        provider: str,
        *,
        owner: str,
        ttl_seconds: int,
        now: int | None = None,
        account_id: str = "",
    ) -> RefreshLease | None:
        """Atomically take the connection's refresh lease, or return ``None``.

        One conditional ``UPDATE`` claims the lease only when it is unheld
        or expired and bumps the generation in the same statement, so two
        replicas racing rotating refresh tokens cannot both win on any
        supported dialect. ``owner`` must be unique per attempt (a random
        token), never a stable replica name: fencing compares it exactly.
        """
        acquired_at = now_epoch() if now is None else now
        expires_at = acquired_at + ttl_seconds
        workspace_id = current_workspace_id()

        def write(session: Session) -> RefreshLease | None:
            require_active_account(session, user_id)
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlConnection)
                    .where(
                        SqlConnection.workspace_id == workspace_id,
                        SqlConnection.user_id == user_id,
                        SqlConnection.provider == provider,
                        SqlConnection.account_id == account_id,
                        or_(
                            SqlConnection.refresh_lease_expires_at.is_(None),
                            SqlConnection.refresh_lease_expires_at <= acquired_at,
                        ),
                    )
                    .values(
                        refresh_lease_owner=owner,
                        refresh_lease_expires_at=expires_at,
                        refresh_generation=SqlConnection.refresh_generation + 1,
                    )
                ),
            )
            if result.rowcount != 1:
                return None
            generation = session.execute(
                select(SqlConnection.refresh_generation).where(
                    SqlConnection.workspace_id == workspace_id,
                    SqlConnection.user_id == user_id,
                    SqlConnection.provider == provider,
                    SqlConnection.account_id == account_id,
                    SqlConnection.refresh_lease_owner == owner,
                )
            ).scalar_one()
            return RefreshLease(owner=owner, generation=generation, expires_at=expires_at)

        return run_write_transaction(self._session_immediate, "acquire_refresh_lease", write)

    def _fenced_update(
        self,
        user_id: str,
        provider: str,
        *,
        lease: RefreshLease,
        account_id: str,
        values: dict[str, Any],
        operation: str,
    ) -> bool:
        """Apply *values* and clear the lease iff *lease* is still current."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            require_active_account(session, user_id)
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlConnection)
                    .where(
                        SqlConnection.workspace_id == workspace_id,
                        SqlConnection.user_id == user_id,
                        SqlConnection.provider == provider,
                        SqlConnection.account_id == account_id,
                        SqlConnection.refresh_generation == lease.generation,
                        SqlConnection.refresh_lease_owner == lease.owner,
                    )
                    .values(
                        **values,
                        refresh_lease_owner=None,
                        refresh_lease_expires_at=None,
                        updated_at=now_epoch(),
                    )
                ),
            )
            return result.rowcount == 1

        return run_write_transaction(self._session_immediate, operation, write)

    def write_refreshed_secret(
        self,
        user_id: str,
        provider: str,
        *,
        lease: RefreshLease,
        secret: dict[str, Any],
        metadata: dict[str, Any],
        account_id: str = "",
    ) -> bool:
        """Persist a refreshed secret under *lease*; ``False`` when fenced out.

        A ``False`` means the lease was lost (expiry takeover, reconnect or
        disconnect) while refreshing: the refreshed secret is discarded and
        must not be vended as if it were stored.
        """
        workspace_id = current_workspace_id()
        context = _enc_context(workspace_id, user_id, provider, account_id)
        secret_enc = self._cipher.encrypt(json.dumps(secret), context=context)
        _check_encrypted_size(secret_enc, self._engine.dialect.name)
        return self._fenced_update(
            user_id,
            provider,
            lease=lease,
            account_id=account_id,
            values={"secret_enc": secret_enc, "metadata_json": json.dumps(metadata)},
            operation="write_refreshed_secret",
        )

    def write_refresh_metadata(
        self,
        user_id: str,
        provider: str,
        *,
        lease: RefreshLease,
        metadata: dict[str, Any],
        account_id: str = "",
    ) -> bool:
        """Persist metadata (e.g. a failure status) under *lease*, fenced."""
        return self._fenced_update(
            user_id,
            provider,
            lease=lease,
            account_id=account_id,
            values={"metadata_json": json.dumps(metadata)},
            operation="write_refresh_metadata",
        )

    def release_refresh_lease(
        self,
        user_id: str,
        provider: str,
        *,
        lease: RefreshLease,
        account_id: str = "",
    ) -> bool:
        """Give up *lease* without writing; ``False`` when already fenced out."""
        return self._fenced_update(
            user_id,
            provider,
            lease=lease,
            account_id=account_id,
            values={},
            operation="release_refresh_lease",
        )

    def get(
        self,
        user_id: str,
        provider: str,
        *,
        account_id: str = "",
        with_secret: bool = False,
    ) -> ProviderConnection | None:
        """Look up a user's connection for *provider*.

        :param with_secret: When ``True``, decrypt the secret onto the returned
            entity (vend path). When ``False`` (default), ``secret`` is ``None``
            — the safe shape for status endpoints that must not surface secrets.
        :returns: ``None`` iff there is no connection row. A returned entity
            always exists; disambiguate its ``secret``: with ``with_secret=False``
            it is ``None`` by construction, while with ``with_secret=True`` a
            ``None`` secret means the ciphertext could not be decrypted (wrong
            key/context or corrupt) — treat that as "reconnect", not "no row".
        """
        with self._session("get") as session:
            row: SqlConnection | Row[Any] | None
            if with_secret:
                row = session.get(
                    SqlConnection, (current_workspace_id(), user_id, provider, account_id)
                )
            else:
                row = session.execute(
                    _SELECT_CONNECTION_METADATA.where(
                        SqlConnection.workspace_id == current_workspace_id(),
                        SqlConnection.user_id == user_id,
                        SqlConnection.provider == provider,
                        SqlConnection.account_id == account_id,
                    )
                ).one_or_none()
            return self._to_entity(row, with_secret=with_secret) if row is not None else None

    def delete(self, user_id: str, provider: str, *, account_id: str = "") -> bool:
        """Remove a user's connection for *provider*. Returns ``True`` if a row went."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlConnection).where(
                        SqlConnection.workspace_id == current_workspace_id(),
                        SqlConnection.user_id == user_id,
                        SqlConnection.provider == provider,
                        SqlConnection.account_id == account_id,
                    )
                ),
            )
            return result.rowcount > 0

        return run_write_transaction(self._session_immediate, "delete", write)

    def list_for_user(self, user_id: str) -> list[ProviderConnection]:
        """All of a user's connections (metadata only), across providers."""
        with self._session("list_for_user") as session:
            rows = session.execute(
                _SELECT_CONNECTION_METADATA.where(
                    SqlConnection.workspace_id == current_workspace_id(),
                    SqlConnection.user_id == user_id,
                )
            ).all()
            return [self._to_entity(r, with_secret=False) for r in rows]

    def list_all(self, *, provider: str | None = None) -> list[ProviderConnection]:
        """All connections (metadata only), optionally filtered by *provider* — tests/admin."""
        with self._session("list_all") as session:
            stmt = _SELECT_CONNECTION_METADATA.where(
                SqlConnection.workspace_id == current_workspace_id()
            )
            if provider is not None:
                stmt = stmt.where(SqlConnection.provider == provider)
            rows = session.execute(stmt).all()
            return [self._to_entity(r, with_secret=False) for r in rows]
