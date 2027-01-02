"""
Persistent store for host registrations.

Hosts are machines connected via ``omnigent host``. The store
tracks which hosts have ever connected, their names, user_ids, and
online/offline status. The ``hosts`` table is the source of truth
for ``GET /v1/hosts`` — all server replicas query it. Live WebSocket
connection state is tracked separately in the in-memory
``HostRegistry`` (one per replica).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from itertools import batched
from typing import cast

from sqlalchemy import Engine, bindparam, case, func, or_, select, true, update
from sqlalchemy import delete as sql_delete
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from omnigent.db.account_authority import require_active_account, session_account_owner_query
from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlHost,
    SqlPreference,
    SqlScheduledTask,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.db.enum_codecs import decode_host_status, encode_host_status
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_availability import HarnessAvailability, is_harness_availability
from omnigent.server.feature_flags import (
    bounded_store_reads_enabled,
    managed_resume_single_flight_enabled,
    rotation_moves_scheduled_tasks_enabled,
)
from omnigent.util.uuid import parse_uuid

# A host is considered live only if its row was touched (connect or
# heartbeat) within this window. The host tunnel writes a heartbeat with
# every ping (every PING_INTERVAL_S, 30s, by default). A deployment's slower
# cadence is capped at this window minus PING_INTERVAL_S (host_ping_interval_s),
# so a connected host's row stays inside this window at any cadence. This freshness
# gate is the safety net for every path that never runs set_offline — hard
# crash, OOM, deploy/replica restart, silent network drop, or a connect that
# died after the online upsert. It must stay >= the tunnel's ping-miss window
# at the default cadence (PING_INTERVAL_S * PING_MISS_THRESHOLD). A deployment
# can configure another window (create_app(host_liveness_ttl_s=...)) for the
# host list and detail, the absent-host answer and the import offline message
# (host_is_live's ttl_s); every other check keeps this one.
HOST_LIVENESS_TTL_S = 90

# Largest primary-key IN list in bounded online_host_ids and get_hosts statements.
# Cloudflare D1 caps a single statement at 100 binds (workspace_id + <=99 host ids).
_ONLINE_HOST_IDS_CHUNK_SIZE = 200
_ONLINE_HOST_IDS_D1_CHUNK_SIZE = 99


def _online_host_ids_chunk_size(dialect_name: str) -> int:
    """Return the primary-key IN-list cap for *dialect_name*."""
    if dialect_name == "cloudflare_d1":
        return min(_ONLINE_HOST_IDS_CHUNK_SIZE, _ONLINE_HOST_IDS_D1_CHUNK_SIZE)
    return _ONLINE_HOST_IDS_CHUNK_SIZE


# Keyset page, overall scan budget, and PK-hydration bounds for ``list_hosts``.
# Cloudflare D1 caps a single statement at 100 binds (workspace_id + user_id + <=98 host ids).
_LIST_HOSTS_PAGE_SIZE = 500
_LIST_HOSTS_MAX_ROWS_SCANNED = 10_000
_LIST_HOSTS_HYDRATE_CHUNK_SIZE = 200
_LIST_HOSTS_D1_HYDRATE_CHUNK_SIZE = 98

# Expire recovery ownership after a minute without renewal.
_MANAGED_RECOVERY_LEASE_S = 60
# Most scheduled tasks one host may have pinned; a host-id rotation moves at most this many.
HOST_PINNED_TASK_LIMIT = 10_000
# Most ids one rotation UPDATE names.
_ROTATION_UPDATE_CHUNK = 500
# Lifecycle lease kinds, keyed by host: a sandbox relaunch, or an in-place resume.
MANAGED_RECOVERY_LEASE = "recovery"
MANAGED_RESUME_LEASE = "resume"

_SELECT_HOST_DISCONNECT_ROW = (
    select(SqlHost)
    .options(load_only(SqlHost.status, SqlHost.updated_at, raiseload=True))
    .where(
        SqlHost.workspace_id == bindparam("workspace_id"),
        SqlHost.host_id == bindparam("host_id"),
        SqlHost.deleted_at.is_(None),
    )
    .with_for_update()
)
_SELECT_HOST_RENEWAL_AUTHORITY = select(SqlHost.user_id, SqlHost.account_generation).where(
    SqlHost.workspace_id == bindparam("workspace_id"),
    SqlHost.host_id == bindparam("host_id"),
)


class _HostOwnershipError(IntegrityError):
    """An ownership refusal, not a retryable insert conflict."""


class HostNameConflictError(ValueError):
    """A host name is held by another row of the same user.

    Not an ``IntegrityError``: the clash persists across retries, so the
    connect path must fail once and tell the host to stop reconnecting.
    """


def _raise_if_name_held(session: Session, *, host_id: str, user_id: str, name: str) -> None:
    """Refuse a write that would violate ``uq_hosts_workspace_user_id_name``.

    The unique key covers tombstoned rows too, so a deleted managed host can
    block a name until its provider cleanup finishes.
    """
    holder = session.execute(
        select(SqlHost)
        .prefix_with("/*+ MAX_EXECUTION_TIME(1000) */", dialect="mysql")
        .with_hint(SqlHost, "FORCE INDEX (uq_hosts_workspace_user_id_name)", dialect_name="mysql")
        .where(
            SqlHost.workspace_id == current_workspace_id(),
            SqlHost.user_id == user_id,
            SqlHost.name == name,
            SqlHost.host_id != host_id,
        )
        .limit(1)
    ).scalar_one_or_none()
    if holder is None:
        return
    if holder.deleted_at is not None:
        raise HostNameConflictError(
            f"host name {name!r} is still held by a host being deleted; "
            "retry once its cleanup completes, or rename this host"
        )
    raise HostNameConflictError(
        f"host name {name!r} is already used by another host of this user "
        f"(host_id {holder.host_id!r}); rename one of the two hosts in its config.yaml"
    )


@dataclass
class Host:
    """
    A registered host machine.

    :param host_id: Stable identifier from the host's local
        ``~/.omnigent/config.yaml``, e.g. ``"host_a1b2c3d4..."``.
    :param name: Human-readable name, e.g. ``"corey-laptop"``.
    :param user_id: User ID from the Databricks auth Bearer token,
        e.g. ``"corey.zumar@databricks.com"``.
    :param status: ``"online"`` or ``"offline"``.
    :param created_at: Unix epoch seconds of first registration.
    :param updated_at: Unix epoch seconds the row was last touched —
        a status change (connect/disconnect) or a tunnel heartbeat.
        Used as the host's last-seen for the liveness freshness gate
        (see :data:`HOST_LIVENESS_TTL_S`).
    :param sandbox_provider: Sandbox provider backing a SERVER-MANAGED
        host (``host_type="managed"`` sessions), e.g. ``"modal"``.
        ``None`` for external (user-connected) hosts — non-``None``
        marks the host as server-managed.
    :param sandbox_id: Provider-assigned id of the sandbox generation
        currently backing a managed host, e.g. ``"sb-a1b2c3"`` — what
        termination is issued against. ``None`` for external hosts and
        managed hosts whose prior generation was reaped while the durable
        host/session binding remains available for relaunch.
    :param terminating_sandbox_id: Provider-assigned id detached from the
        active generation and awaiting provider termination. A newly launched
        generation may coexist in ``sandbox_id`` while this cleanup retries.
    :param deleted_at: Logical deletion timestamp. A managed host with pending
        provider cleanup keeps an internal tombstone row until cleanup succeeds.
    :param configured_harnesses: Per-harness readiness reported in the
        host's last ``host.hello`` frame, e.g.
        ``{"claude-sdk": True, "codex": False}``. ``None`` when the
        host has never reported it (older host build) — unknown, not
        "nothing configured".
    """

    host_id: str
    name: str
    user_id: str
    status: str
    created_at: int
    updated_at: int
    sandbox_provider: str | None = None
    sandbox_id: str | None = None
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    terminating_sandbox_id: str | None = None
    deleted_at: int | None = None
    account_generation: str | None = None


ManagedSandboxScanCursor = tuple[str, int, str]
ManagedSandboxScanRow = tuple[int, Host]


def host_is_live(host: Host, now: int | None = None, ttl_s: int | None = None) -> bool:
    """
    Return whether a :class:`Host` is online and recently seen.

    Pure helper over an already-loaded entity (no DB access), so
    callers that already hold a :class:`Host` — or a list of them —
    don't re-query per row. A host is live only when its ``status`` is
    ``"online"`` **and** its last-seen (``updated_at``) is within the
    freshness window; the freshness half is what catches a host that
    died without a graceful disconnect.

    :param host: The host entity to evaluate.
    :param now: Unix epoch seconds to measure freshness against;
        defaults to the current time. Pass an explicit value to
        classify many hosts against one consistent clock.
    :param ttl_s: Freshness window in seconds; a row older than this is
        aged out even if still ``"online"``. Defaults to
        :data:`HOST_LIVENESS_TTL_S`. The host list and detail, the
        absent-host answer and the import offline message pass the
        deployment's configured window here; every other caller keeps the
        default.
    :returns: ``True`` when the host is online and fresh.
    """
    ref = now if now is not None else now_epoch()
    window = ttl_s if ttl_s is not None else HOST_LIVENESS_TTL_S
    return host.status == "online" and host.updated_at >= ref - window


_logger = logging.getLogger(__name__)


def _parse_configured_harnesses(raw: str | None) -> dict[str, HarnessAvailability] | None:
    """
    Parse the JSON-encoded ``hosts.configured_harnesses`` column.

    Tolerant: ``NULL``, malformed JSON, or a non-object payload all
    map to ``None`` ("unknown") — a corrupt column value must degrade
    to no-warning in the UI, never break host listing. Entries with a
    unsupported readiness value are dropped for the same reason.

    :param raw: The raw column value, e.g.
        ``'{"claude-sdk": true, "codex": false}'`` or ``None``.
    :returns: The readiness map, or ``None`` when absent or unparseable.
    """
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("Ignoring malformed hosts.configured_harnesses value")
        return None
    if not isinstance(parsed, dict):
        return None
    return {k: v for k, v in parsed.items() if isinstance(k, str) and is_harness_availability(v)}


def _row_to_host(row: SqlHost) -> Host:
    """
    Convert a :class:`SqlHost` ORM row to a :class:`Host` entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`Host` dataclass instance.
    """
    return Host(
        host_id=row.host_id,
        name=row.name,
        user_id=row.user_id,
        status=decode_host_status(row.status),
        created_at=row.created_at,
        updated_at=row.updated_at,
        sandbox_provider=row.sandbox_provider,
        sandbox_id=row.sandbox_id,
        terminating_sandbox_id=row.terminating_sandbox_id,
        deleted_at=row.deleted_at,
        account_generation=row.account_generation,
        configured_harnesses=_parse_configured_harnesses(row.configured_harnesses),
    )


def hash_host_launch_token(token: str) -> str:
    """
    Digest a managed-host launch token for storage / lookup.

    Only the digest is ever persisted (``hosts.token_hash``), so a
    database leak does not leak usable credentials, and the
    tunnel-side lookup is by digest — the raw token never touches a
    query.

    :param token: The raw launch token, e.g. the value of
        ``secrets.token_urlsafe(32)``.
    :returns: Hex SHA-256 digest, e.g. ``"9f86d08..."`` (64 chars).
    """
    return hashlib.sha256(token.encode()).hexdigest()


def _delete_host_row(session: Session, row: SqlHost) -> None:
    session.delete(row)
    keys = ["recovery:" + row.host_id, "retained_sandbox:" + row.host_id]
    if managed_resume_single_flight_enabled():
        # A replica that died mid-resume leaves its expired resume lease behind.
        keys.append(f"{MANAGED_RESUME_LEASE}:{row.host_id}")
    session.execute(
        sql_delete(SqlPreference).where(
            SqlPreference.workspace_id == current_workspace_id(),
            SqlPreference.user_id == "__host_lifecycle__",
            SqlPreference.key.in_(keys),
        )
    )


def delete_host_in_session(session: Session, row: SqlHost) -> Host:
    """Delete an already locked host while retaining pending provider cleanup."""
    host_id = row.host_id
    deleted = _row_to_host(row)
    session.execute(
        update(SqlConversationMetadata)
        .where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.host_id == host_id,
        )
        .values(host_id=None)
    )
    if row.sandbox_provider is None or (
        row.sandbox_id is None and row.terminating_sandbox_id is None
    ):
        _delete_host_row(session, row)
        return deleted
    row.token_hash = None
    row.token_expires_at = None
    row.status = encode_host_status("offline")
    row.deleted_at = row.deleted_at or now_epoch()
    return _row_to_host(row)


def lock_host_for_binding(session: Session, host_id: str | None) -> None:
    """Serialize new bindings with automatic sandbox teardown."""
    if host_id is None:
        return
    host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
    # Legacy/imported sessions can record an unregistered host; launch admission
    # still requires a registered host. A tombstone can never accept new work.
    if host is not None and host.deleted_at is not None:
        raise OmnigentError("Host is being deleted", code=ErrorCode.CONFLICT)


def delete_unused_host_in_session(session: Session, row: SqlHost) -> Host | None:
    """Claim teardown under the host lock only after every binding is released."""
    if row.sandbox_provider is None or host_has_bindings_in_session(session, row):
        return None
    return delete_host_in_session(session, row)


def require_room_for_pinned_task(session: Session, host_id: str) -> None:
    """Refuse a new scheduled-task pin on a host that already has the most allowed.

    Off unless ``rotation_moves_scheduled_tasks`` is on, so a rotation can move them all.
    The count reads at most ``HOST_PINNED_TASK_LIMIT`` ids on the (workspace_id, host_id)
    index. It isn't locked, so concurrent pins can pass it together; a rotation moves at
    most the limit either way.

    :raises OmnigentError: ``conflict`` when the host is at the limit.
    """
    if not rotation_moves_scheduled_tasks_enabled():
        return
    pinned_ids = (
        select(SqlScheduledTask.id)
        .where(
            SqlScheduledTask.workspace_id == current_workspace_id(),
            SqlScheduledTask.host_id == host_id,
        )
        .limit(HOST_PINNED_TASK_LIMIT)
        .subquery()
    )
    pinned = session.scalar(select(func.count()).select_from(pinned_ids)) or 0
    if pinned >= HOST_PINNED_TASK_LIMIT:
        raise OmnigentError(
            f"This host already has the maximum of {HOST_PINNED_TASK_LIMIT:,} "
            "scheduled tasks pinned to it",
            code=ErrorCode.CONFLICT,
        )


def host_has_bindings_in_session(
    session: Session, row: SqlHost, *, except_conversation_id: str | None = None
) -> bool:
    """Check session and retained-task bindings while holding the host lock.

    :param except_conversation_id: A session to ignore, e.g. the one being retired.
    """
    from omnigent.db.enum_codecs import encode_scheduled_task_state

    # Current reads see admissions committed after a MySQL REPEATABLE READ snapshot.
    retained = session.get(
        SqlPreference,
        (current_workspace_id(), "__host_lifecycle__", "retained_sandbox:" + row.host_id),
        with_for_update=True,
        populate_existing=True,
    )
    if retained is not None:
        task = session.get(
            SqlScheduledTask,
            (current_workspace_id(), retained.value),
            with_for_update=True,
            populate_existing=True,
        )
        if task is not None and task.state != encode_scheduled_task_state("deleted"):
            return True
    bound_filters = [
        SqlConversationMetadata.workspace_id == current_workspace_id(),
        SqlConversationMetadata.host_id == row.host_id,
    ]
    if except_conversation_id is not None:
        bound_filters.append(SqlConversationMetadata.id != except_conversation_id)
    bound = session.scalar(
        select(SqlConversationMetadata.id).where(*bound_filters).limit(1).with_for_update()
    )
    return bound is not None


class HostStore:
    """
    Persistent store for host registrations backed by SQLAlchemy.

    :param storage_location: SQLAlchemy database URI, e.g.
        ``"sqlite:///hosts.db"``.
    """

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """
        Initialize the host store.

        :param storage_location: SQLAlchemy database URI, e.g.
            ``"sqlite:///hosts.db"``.
        """
        self._engine: Engine = get_or_create_engine(
            storage_location, **schema_options(schema_policy)
        )
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.host_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.host_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.host_store",
            immediate=True,
        )
        # Same immediate maker kept under its own name: lifecycle transitions
        # (sandbox replacement / deletion) serialize on row locks through it.
        self._lifecycle_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.host_store",
            immediate=True,
        )

    def upsert_on_connect(
        self,
        host_id: str,
        name: str,
        user_id: str,
        *,
        allow_host_id_reown: bool = False,
        configured_harnesses: dict[str, HarnessAvailability] | None = None,
        managed_token: str | None = None,
    ) -> Host:
        """
        Register or update a host on WebSocket connect.

        Inserts a new row if ``host_id`` does not exist, otherwise
        updates ``name``, ``user_id``, ``status``, and ``updated_at``.
        Called by the host tunnel endpoint when a host sends its
        ``host.hello`` frame.

        The upsert keys on the ``(user_id, name)`` primary key, but
        ``host_id`` carries its own UNIQUE constraint. When the same
        physical host re-registers under a *different* user_id (e.g. a
        local server respawned with a flipped auth posture changes the
        user_id between an accounts user and the reserved ``local`` user),
        the ``(user_id, name)`` lookup misses and a plain INSERT would
        collide on ``host_id``. That collision is a deliberate W2-class
        boundary in shared deployments — a different user must not be
        able to claim another user's host_id — so re-owning is gated
        behind *allow_host_id_reown*, which the server sets only for the
        loopback single-user local server. Remote / multi-user servers
        never set it, so the hijack boundary stays intact (the INSERT
        raises ``IntegrityError`` and fails the handshake closed).

        :param host_id: Stable host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param name: Human-readable name from ``config.yaml``, e.g.
            ``"corey-laptop"``.
        :param user_id: Authenticated user ID from the Bearer token,
            e.g. ``"corey.zumar@databricks.com"``.
        :param allow_host_id_reown: When ``True`` and a row already
            exists for *host_id* under a different ``(user_id, name)``,
            re-own that row in place (preserving the ``host_id`` and its
            conversation bindings) instead of inserting. Intended solely
            for the single-user loopback local server.
        :param configured_harnesses: Per-harness readiness from the
            host's ``host.hello`` frame, e.g. ``{"claude-sdk": True}``.
            Written on every connect — including ``None`` from an older
            host that doesn't report it, which correctly resets any
            stale value back to "unknown".
        :param managed_token: Raw launch token for a managed host. When set,
            registration atomically revalidates the current credential instead
            of performing the external-host upsert path.
        :returns: The upserted :class:`Host`.
        """
        now = now_epoch()
        harnesses_json = (
            json.dumps(configured_harnesses) if configured_harnesses is not None else None
        )

        def write(session: Session) -> Host:
            generation = require_active_account(session, user_id)
            if managed_token is not None:
                result = cast(
                    CursorResult[tuple[object]],
                    session.execute(
                        update(SqlHost)
                        .where(
                            SqlHost.workspace_id == current_workspace_id(),
                            SqlHost.host_id == host_id,
                            SqlHost.user_id == user_id,
                            SqlHost.token_hash == hash_host_launch_token(managed_token),
                            SqlHost.token_expires_at.is_not(None),
                            SqlHost.token_expires_at >= now,
                            SqlHost.sandbox_id.is_not(None),
                            SqlHost.deleted_at.is_(None),
                        )
                        .values(
                            name=name,
                            status=encode_host_status("online"),
                            updated_at=now,
                            configured_harnesses=harnesses_json,
                        )
                    ),
                )
                if result.rowcount != 1:
                    raise ValueError("managed host launch token is no longer valid")
                managed_row = session.get(SqlHost, (current_workspace_id(), host_id))
                if managed_row is None:
                    raise ValueError("managed host registration disappeared")
                return _row_to_host(managed_row)

            # Read after any pending disconnect so the ORM restores online status.
            row = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            if row is not None:
                if row.deleted_at is not None:
                    raise ValueError("host has been deleted")
                # W2-class boundary: a different user must not claim another
                # user's host_id. Raise the same IntegrityError the old UNIQUE
                # constraint produced so the tunnel handler rejects the hijack.
                if row.user_id != user_id and not allow_host_id_reown:
                    raise _HostOwnershipError(
                        "host_id already owned by a different user",
                        params={"host_id": host_id, "user_id": user_id},
                        orig=Exception("UNIQUE constraint failed: hosts.host_id"),
                    )
                # Known host_id (same user_id, or reown opted in): update
                # user_id/name in case they changed, then refresh status and timestamp.
                if row.user_id != user_id or row.name != name:
                    _raise_if_name_held(session, host_id=host_id, user_id=user_id, name=name)
                row.user_id = user_id
                row.account_generation = generation
                row.name = name
                row.status = encode_host_status("online")
                row.updated_at = now
                row.configured_harnesses = harnesses_json
                return _row_to_host(row)

            # host_id is new — check whether (workspace_id, user_id, name)
            # already exists. If it does, the same machine regenerated its
            # identity file: this is a host_id rotation. If allow_host_id_reown
            # is set, also check if any row holds this host_id under a different
            # user_id and re-own it instead of inserting.
            if allow_host_id_reown:
                reowned = self._reown_host_id(
                    session,
                    host_id=host_id,
                    name=name,
                    user_id=user_id,
                    generation=generation,
                    now=now,
                    configured_harnesses_json=harnesses_json,
                )
                if reowned is not None:
                    return reowned

            existing_by_name = session.execute(
                select(SqlHost)
                .with_hint(
                    SqlHost, "FORCE INDEX (uq_hosts_workspace_user_id_name)", dialect_name="mysql"
                )
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.user_id == user_id,
                    SqlHost.name == name,
                    SqlHost.deleted_at.is_(None),
                )
            ).scalar_one_or_none()
            if existing_by_name is not None:
                # Same (user_id, name), different host_id: identity rotation.
                # host_id is now part of the PK, so we can't UPDATE it via the
                # ORM — delete the old row and insert a fresh one that carries
                # the new host_id while preserving created_at.
                row = self._rotate_host_id(
                    session,
                    existing_by_name,
                    host_id,
                    now,
                    harnesses_json,
                )
                return _row_to_host(row)

            # No live holder remains, so only a tombstone can hold the name.
            _raise_if_name_held(session, host_id=host_id, user_id=user_id, name=name)

            # Genuinely new host: plain INSERT.
            row = SqlHost(
                account_generation=generation,
                user_id=user_id,
                name=name,
                host_id=host_id,
                status=encode_host_status("online"),
                created_at=now,
                updated_at=now,
                configured_harnesses=harnesses_json,
            )
            session.add(row)
            return _row_to_host(row)

        try:
            return run_write_transaction(self._session_immediate, "upsert_host_on_connect", write)
        except _HostOwnershipError:
            raise
        except IntegrityError:
            # A concurrent reservation or connection can win the first insert.
            # Retry in a fresh transaction, rechecking ownership and deletion.
            return run_write_transaction(self._session_immediate, "upsert_host_on_connect", write)

    @staticmethod
    def _rotate_host_id(
        session: Session,
        row: SqlHost,
        new_host_id: str,
        now: int,
        harnesses_json: str | None,
    ) -> SqlHost:
        """Replace a host row's host_id while repointing its conversations and tasks.

        ``host_id`` is now part of the PK, so an in-place UPDATE is not
        possible via the ORM. The rotation is:

        1. Capture the conversation ids bound to the old host_id.
        2. NULL them so nothing references the old PK value.
        3. DELETE the old row (host_id was the PK member being changed).
        4. INSERT a new row with the new host_id, preserving ``created_at``.
        5. Reattach the captured conversations to the new host_id.
        6. While ``rotation_moves_scheduled_tasks`` is on, repoint the owner's scheduled
           tasks pinned to the old host_id, so their runs don't fail with host_not_found.

        All steps run inside the caller's transaction so a failure rolls
        the whole upsert back.

        :param session: The active SQLAlchemy session.
        :param row: The existing host row whose ``host_id`` rotates.
        :param new_host_id: The host_id the host reconnected with.
        :param now: Unix epoch seconds for the updated_at timestamp.
        :param harnesses_json: JSON-encoded harness readiness, or None.
        :returns: The newly inserted :class:`SqlHost` row.
        """
        old_host_id = row.host_id
        # Preserve durable fields from the outgoing row before deletion.
        created_at = row.created_at
        user_id = row.user_id
        generation = row.account_generation
        name = row.name
        token_hash = row.token_hash
        token_expires_at = row.token_expires_at
        sandbox_provider = row.sandbox_provider
        sandbox_id = row.sandbox_id
        terminating_sandbox_id = row.terminating_sandbox_id

        bound_ids = list(
            session.execute(
                select(SqlConversationMetadata.id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.host_id == old_host_id,
                )
            ).scalars()
        )
        if bound_ids:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.host_id == old_host_id,
                )
                .values(host_id=None)
            )
            session.flush()

        # Delete the old PK row and insert a new one with the rotated host_id.
        session.execute(
            sql_delete(SqlHost).where(
                SqlHost.workspace_id == current_workspace_id(),
                SqlHost.host_id == old_host_id,
            )
        )
        session.flush()

        new_row = SqlHost(
            account_generation=generation,
            workspace_id=current_workspace_id(),
            host_id=new_host_id,
            user_id=user_id,
            name=name,
            status=encode_host_status("online"),
            created_at=created_at,
            updated_at=now,
            token_hash=token_hash,
            token_expires_at=token_expires_at,
            sandbox_provider=sandbox_provider,
            sandbox_id=sandbox_id,
            terminating_sandbox_id=terminating_sandbox_id,
            configured_harnesses=harnesses_json,
        )
        session.add(new_row)
        session.flush()

        if bound_ids:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(bound_ids),
                )
                .values(host_id=new_host_id)
            )
            session.flush()

        if rotation_moves_scheduled_tasks_enabled():
            HostStore._repoint_rotated_scheduled_tasks(
                session, user_id=user_id, old_host_id=old_host_id, new_host_id=new_host_id
            )
        return new_row

    @staticmethod
    def _repoint_rotated_scheduled_tasks(
        session: Session, *, user_id: str | None, old_host_id: str, new_host_id: str
    ) -> None:
        """Move the scheduled tasks pinned to a rotated host onto its new host_id.

        A task's run only accepts a host its owner owns, so only this owner's tasks
        and owner-less ones (from servers without accounts) move. One read on the
        (workspace_id, host_id) index returns at most ``HOST_PINNED_TASK_LIMIT + 1``
        pins; at most ``HOST_PINNED_TASK_LIMIT`` move, by primary key, and any past
        that stay on the old id.

        :param session: The rotation's active session.
        :param user_id: The host's owner, or ``None`` for an owner-less host.
        :param old_host_id: The host_id being retired, e.g. ``"3f2a..."``.
        :param new_host_id: The host_id the host reconnected with.
        """
        workspace_id = current_workspace_id()
        pinned = session.execute(
            select(SqlScheduledTask.id, SqlScheduledTask.user_id)
            .where(
                SqlScheduledTask.workspace_id == workspace_id,
                SqlScheduledTask.host_id == old_host_id,
            )
            .limit(HOST_PINNED_TASK_LIMIT + 1)
        ).all()
        if len(pinned) > HOST_PINNED_TASK_LIMIT:
            _logger.warning(
                "host %s rotated to %s with more than %d pinned scheduled tasks; "
                "the rest stay on the old host id",
                old_host_id,
                new_host_id,
                HOST_PINNED_TASK_LIMIT,
            )
        # Other owners' tasks could never run on this host, so they stay where they are.
        movable = sorted(row.id for row in pinned if row.user_id in (user_id, None))
        for chunk in batched(movable[:HOST_PINNED_TASK_LIMIT], _ROTATION_UPDATE_CHUNK):
            session.execute(
                update(SqlScheduledTask)
                .where(
                    SqlScheduledTask.workspace_id == workspace_id,
                    SqlScheduledTask.id.in_(chunk),
                    SqlScheduledTask.host_id == old_host_id,
                )
                .values(host_id=new_host_id)
            )
        if movable:
            session.flush()

    def _reown_host_id(
        self,
        session: Session,
        *,
        host_id: str,
        name: str,
        user_id: str,
        generation: str | None,
        now: int,
        configured_harnesses_json: str | None = None,
    ) -> Host | None:
        """Re-own an existing host_id row under a new ``(user_id, name)``.

        Used only when ``upsert_on_connect`` opts in via
        ``allow_host_id_reown`` (the single-user loopback local server).
        Updates ``user_id``, ``name``, ``status``, and ``updated_at`` on the
        row that already holds *host_id*, leaving ``host_id`` itself
        unchanged so the ``conversations.host_id`` foreign-key bindings
        survive the user_id change. ``(workspace_id, user_id, name)`` is a
        unique constraint (the PK is ``(workspace_id, host_id)``), so the
        change is issued as a Core ``UPDATE`` rather than loading and
        mutating the ORM object in place.

        :param session: The active SQLAlchemy session.
        :param host_id: Host identifier whose row should be re-owned,
            e.g. ``"host_a1b2c3d4..."``.
        :param name: New host name to record, e.g. ``"corey-laptop"``.
        :param user_id: New user_id to record, e.g. ``"local"`` or
            ``"corey.zumar@databricks.com"``.
        :param configured_harnesses_json: JSON-encoded readiness map from
            the connecting host's hello, e.g.
            ``'{"claude-sdk": true}'``, or ``None`` when unreported.
            Written like the normal connect paths so a re-owned row
            carries fresh (not stale) readiness.
        :returns: The re-owned :class:`Host`, or ``None`` if no row holds
            *host_id* (caller falls through to a normal insert).
        """
        existing = session.execute(
            select(SqlHost).where(
                SqlHost.workspace_id == current_workspace_id(),
                SqlHost.host_id == host_id,
                SqlHost.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if existing is None:
            return None
        created_at = existing.created_at
        session.execute(
            update(SqlHost)
            .where(
                SqlHost.workspace_id == current_workspace_id(),
                SqlHost.host_id == host_id,
                SqlHost.deleted_at.is_(None),
            )
            .values(
                user_id=user_id,
                account_generation=generation,
                name=name,
                status=encode_host_status("online"),
                updated_at=now,
                configured_harnesses=configured_harnesses_json,
            )
        )
        return Host(
            host_id=host_id,
            name=name,
            user_id=user_id,
            status="online",
            created_at=created_at,
            updated_at=now,
            account_generation=generation,
            sandbox_provider=existing.sandbox_provider,
            sandbox_id=existing.sandbox_id,
            configured_harnesses=_parse_configured_harnesses(configured_harnesses_json),
        )

    def set_offline(self, host_id: str, *, cancelled: Callable[[], bool] | None = None) -> None:
        """
        Mark a host as offline when its WebSocket disconnects.

        No-op if the host does not exist (the disconnect callback
        may fire after a failed registration).

        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param cancelled: Optional abandonment check after acquiring the row lock.
        """
        updated_at = now_epoch()

        def write(session: Session) -> None:
            row = session.execute(
                _SELECT_HOST_DISCONNECT_ROW,
                {"workspace_id": current_workspace_id(), "host_id": host_id},
            ).scalar_one_or_none()
            # A timed-out worker must not write after a reconnect. Once locked,
            # any later reconnect waits for this transaction to finish.
            if row is not None and not (cancelled is not None and cancelled()):
                row.status = encode_host_status("offline")
                row.updated_at = updated_at

        run_write_transaction(self._session_immediate, "set_host_offline", write)

    def update_harness_readiness(
        self,
        host_id: str,
        configured_harnesses: dict[str, HarnessAvailability],
    ) -> None:
        """Replace a connected host's live per-harness readiness map.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param configured_harnesses: Current readiness keyed by harness spelling.
        """
        harnesses_json = json.dumps(configured_harnesses)
        updated_at = now_epoch()

        def write(session: Session) -> None:
            session.execute(
                update(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    SqlHost.deleted_at.is_(None),
                )
                .values(
                    configured_harnesses=harnesses_json,
                    updated_at=updated_at,
                )
            )

        run_write_transaction(self._session_immediate, "update_harness_readiness", write)

    def heartbeat(
        self,
        host_id: str,
        *,
        managed_token: str | None = None,
        token_ttl_s: int | None = None,
        observed_at: int | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """
        Refresh a host's last-seen timestamp while its tunnel is alive.

        Bumps ``updated_at`` to now so the liveness freshness gate
        (see :data:`HOST_LIVENESS_TTL_S`) keeps treating the host as
        online. Called from the host tunnel's heartbeat writer with every
        ping. Does not change ``status`` — a host whose ping loop is running
        is, by construction, still ``"online"``.

        A managed tunnel also renews its current launch token. Only an already
        authenticated connection may request renewal, including after expiry;
        new connections must still pass :meth:`resolve_launch_token`.

        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param managed_token: Credential accepted when this tunnel connected.
            Guards against renewing a revoked or replaced sandbox generation.
        :param token_ttl_s: Provider's validity window when renewal is due.
            ``None`` persists only liveness, keeping the existing expiry.
        :param observed_at: Timestamp captured before dispatching the heartbeat.
        :param cancelled: Whether the originating tunnel abandoned this write.
        """
        if token_ttl_s is not None and (managed_token is None or token_ttl_s <= 0):
            raise ValueError("token renewal requires a managed token and a positive TTL")
        updated_at = now_epoch() if observed_at is None else observed_at

        def write(session: Session) -> None:
            if cancelled is not None and cancelled():
                return
            statement = (
                update(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    SqlHost.deleted_at.is_(None),
                )
                .values(updated_at=updated_at)
            )
            if managed_token is not None:
                statement = statement.where(
                    SqlHost.token_hash == hash_host_launch_token(managed_token),
                    SqlHost.token_expires_at.is_not(None),
                    SqlHost.status == encode_host_status("online"),
                    SqlHost.sandbox_provider.is_not(None),
                    SqlHost.sandbox_id.is_not(None),
                    or_(
                        SqlHost.terminating_sandbox_id.is_(None),
                        SqlHost.terminating_sandbox_id != SqlHost.sandbox_id,
                    ),
                )
                if token_ttl_s is not None:
                    row = session.execute(
                        _SELECT_HOST_RENEWAL_AUTHORITY,
                        {"workspace_id": current_workspace_id(), "host_id": host_id},
                    ).one_or_none()
                    if row is None:
                        return
                    require_active_account(session, row.user_id, generation=row.account_generation)
                    expires_at = updated_at + token_ttl_s
                    statement = statement.values(
                        token_expires_at=case(
                            (SqlHost.token_expires_at < expires_at, expires_at),
                            else_=SqlHost.token_expires_at,
                        )
                    )
            session.execute(statement)
            # UPDATE may wait for a row lock after the tunnel has disconnected.
            if cancelled is not None and cancelled():
                session.rollback()

        run_write_transaction(self._session_immediate, "update_host_heartbeat", write)

    def is_online(self, host_id: str) -> bool:
        """
        Return whether a host is currently live, cross-replica.

        A host counts as live only when its row is ``status="online"``
        **and** its last-seen (``updated_at``) is within
        :data:`HOST_LIVENESS_TTL_S`. The freshness check is what
        catches a host that died without a graceful disconnect: the
        ``status`` flag alone stays ``"online"`` forever in that case
        (set_offline only runs on a clean tunnel close), so a stale
        timestamp is the only reliable signal that the host is gone.

        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :returns: ``True`` when the host is online and its last-seen is
            fresh; ``False`` if unknown, offline, or stale.
        """
        row = self.get_host(host_id)
        return row is not None and host_is_live(row)

    def owner_may_have_online_host(
        self, owner_id: str, *, user_hosts_only: bool = False, ttl_s: int | None = None
    ) -> bool:
        """Refuse only when a bounded owner scan proves no host is live.

        More than twenty rows leaves liveness unknown, preserving ordinary creation.
        ``user_hosts_only`` leaves out server-managed sandboxes; ``ttl_s`` is the
        liveness window, as in :func:`host_is_live`.
        """
        with self._session("owner_may_have_online_host") as session:
            rows = session.scalars(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.user_id == owner_id,
                )
                .order_by(SqlHost.name)
                .limit(21)
            ).all()
            now = now_epoch()
            hosts = (_row_to_host(row) for row in rows if row.deleted_at is None)
            return len(rows) > 20 or any(
                host_is_live(host, now, ttl_s)
                for host in hosts
                if not (user_hosts_only and host.sandbox_provider is not None)
            )

    def online_host_ids(self, host_ids: list[str]) -> set[str]:
        """
        Return the subset of ``host_ids`` that are currently live.

        Bulk variant of :meth:`is_online` for the sidebar online-dot
        batch path: one ``SELECT ... WHERE host_id IN (...)`` instead
        of a per-host query. Liveness applies the same
        status-plus-freshness gate as :meth:`is_online`, classifying
        every row against one consistent clock.

        :param host_ids: Host identifiers to check, e.g.
            ``["host_abc123", "host_def456"]``. Duplicates are
            tolerated; empty input returns an empty set without
            touching the database.
        :returns: The set of ids whose host row is online and fresh.
            Unknown, offline, or stale ids are absent.
        """
        if not host_ids:
            return set()
        ref = now_epoch()
        online_code = encode_host_status("online")
        if bounded_store_reads_enabled():
            # Deduplicate DB-equivalent 16-byte UUID spellings (bare hex, dashed, host_-prefixed)
            # while passing non-UUID and short-decoded strings through verbatim for legacy parity.
            canonical_ids: set[str] = set()
            passthrough_ids: list[str] = []
            for host_id in dict.fromkeys(host_ids):
                parsed = parse_uuid(host_id)
                if parsed is not None:
                    canonical_ids.add(parsed)
                else:
                    passthrough_ids.append(host_id)
            query_ids = sorted(canonical_ids) + passthrough_ids
            chunk_size = _online_host_ids_chunk_size(self._engine.dialect.name)
            workspace_id = current_workspace_id()
            multi_chunk = len(query_ids) > chunk_size
            if multi_chunk:
                # Release any ambient shared_read_scope() checkout before opening sequential
                # per-chunk transactions so pool_size=1, max_overflow=0 never deadlocks.
                release_shared_read_session(self._engine)
            session_maker = self._unshared_session if multi_chunk else self._session
            online: set[str] = set()
            for start in range(0, len(query_ids), chunk_size):
                chunk = query_ids[start : start + chunk_size]
                with session_maker("select_online_host_ids") as session:
                    rows = session.execute(
                        select(SqlHost.host_id, SqlHost.status, SqlHost.updated_at)
                        .with_hint(SqlHost, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlHost.workspace_id == workspace_id,
                            SqlHost.host_id.in_(chunk),
                            SqlHost.deleted_at.is_(None),
                        )
                    ).all()
                online.update(
                    row.host_id
                    for row in rows
                    if row.status == online_code and row.updated_at >= ref - HOST_LIVENESS_TTL_S
                )
            return online

        unique_ids = list(set(host_ids))
        with self._session("select_online_host_ids") as session:
            rows = session.execute(
                select(SqlHost.host_id, SqlHost.status, SqlHost.updated_at).where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id.in_(unique_ids),
                    SqlHost.deleted_at.is_(None),
                )
            ).all()
        return {
            row.host_id
            for row in rows
            if row.status == online_code and row.updated_at >= ref - HOST_LIVENESS_TTL_S
        }

    def list_hosts(self, user_id: str) -> list[Host]:
        """
        List all hosts owned by a specific user.

        Returns both online and offline hosts, ordered by
        ``updated_at`` descending (most recently active first).

        :param user_id: User ID to filter by, e.g.
            ``"corey.zumar@databricks.com"``.
        :returns: List of :class:`Host` entities.
        """
        if bounded_store_reads_enabled():
            # Page tombstones too to preserve the index scan; release shared reads before
            # opening page transactions. Project only key/tombstone columns so deleted rows
            # never materialize full ORM objects, enforce an overall scan cap, then hydrate
            # only live hosts by primary key.
            workspace_id = current_workspace_id()
            dialect_name = self._engine.dialect.name
            live_host_ids: set[str] = set()
            after_name: str | None = None
            rows_scanned = 0
            release_shared_read_session(self._engine)
            while True:
                remaining = _LIST_HOSTS_MAX_ROWS_SCANNED - rows_scanned
                page_limit = min(_LIST_HOSTS_PAGE_SIZE, remaining + 1)
                stmt = (
                    select(SqlHost.host_id, SqlHost.name, SqlHost.deleted_at)
                    .with_hint(
                        SqlHost,
                        "FORCE INDEX (uq_hosts_workspace_user_id_name)",
                        dialect_name="mysql",
                    )
                    .where(
                        SqlHost.workspace_id == workspace_id,
                        SqlHost.user_id == user_id,
                    )
                )
                if after_name is not None:
                    stmt = stmt.where(keyset_after(dialect_name, (SqlHost.name,), (after_name,)))
                stmt = stmt.order_by(SqlHost.name.asc()).limit(page_limit)
                with self._unshared_session("list_hosts") as session:
                    page = list(session.execute(stmt).all())
                rows_scanned += len(page)
                if rows_scanned > _LIST_HOSTS_MAX_ROWS_SCANNED:
                    raise OmnigentError(
                        f"Host list scan limit ({_LIST_HOSTS_MAX_ROWS_SCANNED}) exceeded",
                        code=ErrorCode.INTERNAL_ERROR,
                    )
                for host_id, _name, deleted_at in page:
                    if deleted_at is None:
                        live_host_ids.add(host_id)
                if len(page) < page_limit:
                    break
                after_name = page[-1][1]
            if not live_host_ids:
                return []
            hydrate_chunk = (
                _LIST_HOSTS_D1_HYDRATE_CHUNK_SIZE
                if dialect_name == "cloudflare_d1"
                else _LIST_HOSTS_HYDRATE_CHUNK_SIZE
            )
            sorted_live_ids = sorted(live_host_ids)
            live_hosts: list[Host] = []
            for start in range(0, len(sorted_live_ids), hydrate_chunk):
                chunk = sorted_live_ids[start : start + hydrate_chunk]
                with self._unshared_session("list_hosts") as session:
                    hydrated = session.scalars(
                        select(SqlHost)
                        .with_hint(SqlHost, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlHost.workspace_id == workspace_id,
                            SqlHost.user_id == user_id,
                            SqlHost.host_id.in_(chunk),
                            SqlHost.deleted_at.is_(None),
                        )
                    ).all()
                live_hosts.extend(_row_to_host(row) for row in hydrated)
            live_hosts.sort(key=lambda host: host.updated_at, reverse=True)
            return live_hosts

        with self._session("list_hosts") as session:
            rows = (
                session.query(SqlHost)
                .filter(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.user_id == user_id,
                    SqlHost.deleted_at.is_(None),
                )
                .order_by(SqlHost.updated_at.desc())
                .all()
            )
            return [_row_to_host(row) for row in rows]

    def list_current_managed_sandbox_hosts_page(
        self,
        *,
        after: ManagedSandboxScanCursor | None,
        limit: int,
    ) -> list[ManagedSandboxScanRow]:
        """Page through hosts whose current sandbox-id slot is populated.

        This privileged reaper scan intentionally spans workspaces. Ordering by
        the indexed ``(sandbox_id, workspace_id, host_id)`` tuple makes every
        query bounded while allowing a complete deterministic traversal.

        :param after: Exclusive keyset cursor from the prior page.
        :param limit: Maximum rows returned by this query.
        :returns: ``(workspace_id, host)`` rows in cursor order.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self._session("list_current_managed_sandbox_hosts_page") as session:
            stmt = (
                select(SqlHost)
                .with_hint(SqlHost, "FORCE INDEX (ix_hosts_sandbox_scan)", dialect_name="mysql")
                .where(SqlHost.sandbox_id.is_not(None))
                .order_by(
                    SqlHost.sandbox_id.asc(),
                    SqlHost.workspace_id.asc(),
                    SqlHost.host_id.asc(),
                )
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlHost.sandbox_id, SqlHost.workspace_id, SqlHost.host_id),
                        after,
                    )
                )
            rows = session.execute(stmt).scalars().all()
            return [(row.workspace_id, _row_to_host(row)) for row in rows]

    def list_terminating_managed_sandbox_hosts_page(
        self,
        *,
        after: ManagedSandboxScanCursor | None,
        limit: int,
    ) -> list[ManagedSandboxScanRow]:
        """Page through hosts whose terminating sandbox-id slot is populated.

        This privileged reaper scan intentionally spans workspaces. Ordering by
        the indexed ``(terminating_sandbox_id, workspace_id, host_id)`` tuple
        makes every query bounded while allowing a complete deterministic
        traversal.

        :param after: Exclusive keyset cursor from the prior page.
        :param limit: Maximum rows returned by this query.
        :returns: ``(workspace_id, host)`` rows in cursor order.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self._session("list_terminating_managed_sandbox_hosts_page") as session:
            stmt = (
                select(SqlHost)
                .with_hint(
                    SqlHost,
                    "FORCE INDEX (ix_hosts_terminating_sandbox_scan)",
                    dialect_name="mysql",
                )
                .where(SqlHost.terminating_sandbox_id.is_not(None))
                .order_by(
                    SqlHost.terminating_sandbox_id.asc(),
                    SqlHost.workspace_id.asc(),
                    SqlHost.host_id.asc(),
                )
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlHost.terminating_sandbox_id, SqlHost.workspace_id, SqlHost.host_id),
                        after,
                    )
                )
            rows = session.execute(stmt).scalars().all()
            return [(row.workspace_id, _row_to_host(row)) for row in rows]

    def get_hosts(self, host_ids: set[str]) -> dict[str, Host]:
        """Fetch the requested non-deleted hosts in the current workspace."""
        if not host_ids:
            return {}
        query_ids = list(host_ids)
        chunk_size = _online_host_ids_chunk_size(self._engine.dialect.name)
        workspace_id = current_workspace_id()
        multi_chunk = len(query_ids) > chunk_size
        if multi_chunk:
            release_shared_read_session(self._engine)
        session_maker = self._unshared_session if multi_chunk else self._session
        hosts: dict[str, Host] = {}
        for chunk in batched(query_ids, chunk_size):
            with session_maker("load_hosts") as session:
                rows = session.scalars(
                    select(SqlHost).where(
                        SqlHost.workspace_id == workspace_id,
                        SqlHost.host_id.in_(chunk),
                        SqlHost.deleted_at.is_(None),
                    )
                )
                hosts.update((row.host_id, _row_to_host(row)) for row in rows)
        return hosts

    def get_host(
        self, host_id: str, *, include_deleted: bool = False, user_id: str | None = None
    ) -> Host | None:
        """
        Fetch a single host by ID.

        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param include_deleted: Also return tombstoned hosts awaiting sandbox cleanup.
        :param user_id: When supplied, require this owner in the current workspace.
        :returns: The :class:`Host` if found, otherwise ``None``.
        """
        with self._session("select_host_by_id") as session:
            row = session.execute(
                select(SqlHost).where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    true() if user_id is None else SqlHost.user_id == user_id,
                    true() if include_deleted else SqlHost.deleted_at.is_(None),
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return _row_to_host(row)

    def host_identity_taken(self, *, host_id: str, user_id: str, name: str) -> bool:
        """
        Whether a host row already holds *host_id*, or *name* for *user_id*.

        Counts deleted hosts still awaiting sandbox cleanup: their rows keep
        both keys, so registering a new host under either would fail.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param user_id: The would-be owner, e.g. ``"alice@example.com"``.
        :param name: The would-be display name, e.g. ``"managed-a1b2c3d4"``.
        :returns: ``True`` when either key is taken in this workspace.
        """
        in_workspace = SqlHost.workspace_id == current_workspace_id()
        # Two point lookups, one per key: the primary key for host_id and the
        # (user_id, name) unique key. One WHERE that ORs the keys can seek only
        # the workspace prefix, so MySQL reads every host row in the workspace.
        if bounded_store_reads_enabled():
            with self._session("select_host_identity_taken") as session:
                if (
                    session.scalar(
                        select(SqlHost.host_id)
                        .with_hint(SqlHost, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(in_workspace, SqlHost.host_id == host_id)
                        .limit(1)
                    )
                    is not None
                ):
                    return True
                return (
                    session.scalar(
                        select(SqlHost.host_id)
                        .with_hint(
                            SqlHost,
                            "FORCE INDEX (uq_hosts_workspace_user_id_name)",
                            dialect_name="mysql",
                        )
                        .where(in_workspace, SqlHost.user_id == user_id, SqlHost.name == name)
                        .limit(1)
                    )
                    is not None
                )
        with self._session("select_host_identity_taken") as session:
            return bool(
                session.scalar(
                    select(
                        or_(
                            select(SqlHost.host_id)
                            .where(in_workspace, SqlHost.host_id == host_id)
                            .exists(),
                            select(SqlHost.host_id)
                            .where(in_workspace, SqlHost.user_id == user_id, SqlHost.name == name)
                            .exists(),
                        )
                    )
                )
            )

    def reserve_sandbox_host(
        self, *, host_id: str, name: str, user_id: str, provider: str
    ) -> Host | None:
        """Classify a self-registering sandbox before provisioning starts.

        New reservations are offline and have no launch token. A connection
        arriving after a launch timeout retains this classification. Existing
        rows keep their liveness, credentials, identity and sandbox binding.
        Returns None for a deleted host, a conflicting provider or a name
        already held by another identity for this owner.
        """

        def write(session: Session) -> Host | None:
            generation = require_active_account(session, user_id)
            row = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                name_owner = session.execute(
                    select(SqlHost.host_id).where(
                        SqlHost.workspace_id == current_workspace_id(),
                        SqlHost.user_id == user_id,
                        SqlHost.name == name,
                    )
                ).scalar_one_or_none()
                if name_owner is not None and name_owner != host_id:
                    return None
                now = now_epoch()
                row = SqlHost(
                    account_generation=generation,
                    user_id=user_id,
                    name=name,
                    host_id=host_id,
                    status=encode_host_status("offline"),
                    created_at=now,
                    updated_at=now,
                    sandbox_provider=provider,
                )
                session.add(row)
            else:
                if row.deleted_at is not None:
                    return None
                if row.user_id != user_id:
                    raise ValueError(
                        f"host {host_id!r} is registered to a different user; "
                        "refusing to reserve it"
                    )
                require_active_account(session, user_id, generation=row.account_generation)
                if row.sandbox_provider not in {None, provider}:
                    return None
                row.sandbox_provider = provider
            return _row_to_host(row)

        try:
            return run_write_transaction(self._lifecycle_session, "reserve_sandbox_host", write)
        except IntegrityError:
            # A host connection can insert after our missing-row read. Retry
            # under the lifecycle lock; ownership and provider checks still apply.
            return run_write_transaction(self._lifecycle_session, "reserve_sandbox_host", write)

    def bind_sandbox(self, host_id: str, *, provider: str, sandbox_id: str) -> Host | None:
        """Attach a provider's sandbox ID without changing credentials or reviving a host.

        Call after provisioning, before waiting for a self-registering host.
        Missing, deleted or conflicting bindings fail closed. A new sandbox on
        a non-live row starts its reaping grace explicitly offline; live hosts
        and repeated bindings keep their existing liveness and timestamps.
        """

        def write(session: Session) -> Host | None:
            owner = session.execute(
                select(SqlHost.user_id, SqlHost.account_generation).where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
            ).one_or_none()
            if owner is None:
                return None
            # Lock the account before the host, matching account deletion.
            require_active_account(session, owner.user_id, generation=owner.account_generation)
            row = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None or row.deleted_at is not None:
                return None
            if (row.user_id, row.account_generation) != tuple(owner):
                return None
            if row.terminating_sandbox_id == sandbox_id:
                return None
            if row.sandbox_provider not in {None, provider}:
                return None
            if row.sandbox_id not in {None, sandbox_id}:
                return None
            now = now_epoch()
            if row.sandbox_id is None and not host_is_live(_row_to_host(row), now=now):
                row.status = encode_host_status("offline")
                row.updated_at = now
            row.sandbox_provider = provider
            row.sandbox_id = sandbox_id
            return _row_to_host(row)

        return run_write_transaction(self._lifecycle_session, "bind_host_sandbox", write)

    def register_managed_host(
        self,
        *,
        host_id: str,
        name: str,
        user_id: str,
        token: str,
        provider: str,
        sandbox_id: str,
        token_expires_at: int,
    ) -> Host:
        """
        Create a server-managed sandbox host with its credential.

        Called by the managed-launch orchestration after the sandbox is
        provisioned and BEFORE the in-sandbox host process starts, so
        the launch token is resolvable by the time the host first dials
        the tunnel. The row is created ``"offline"``; the tunnel's
        normal ``upsert_on_connect`` flips it online when the host
        registers.

        :param host_id: Server-generated host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param name: Display name for the host picker, e.g.
            ``"managed-a1b2c3d4"``. Part of the table's
            ``(user_id, name)`` primary key.
        :param user_id: User the managed host acts for, e.g.
            ``"alice@example.com"``.
        :param token: The RAW launch token (hashed here, never stored),
            e.g. the value of ``secrets.token_urlsafe(32)``.
        :param provider: Sandbox provider name, e.g. ``"modal"``.
        :param sandbox_id: Provider-assigned sandbox id, e.g.
            ``"sb-a1b2c3"``.
        :param token_expires_at: Unix epoch seconds after which the
            token no longer authenticates.
        :returns: The registered :class:`Host`.
        """
        now = now_epoch()
        token_hash = hash_host_launch_token(token)

        def write(session: Session) -> Host:
            generation = require_active_account(session, user_id)
            row = SqlHost(
                account_generation=generation,
                user_id=user_id,
                name=name,
                host_id=host_id,
                status=encode_host_status("offline"),
                created_at=now,
                updated_at=now,
                token_hash=token_hash,
                token_expires_at=token_expires_at,
                sandbox_provider=provider,
                sandbox_id=sandbox_id,
            )
            session.add(row)
            return _row_to_host(row)

        return run_write_transaction(self._session_immediate, "register_managed_host", write)

    def claim_managed_recovery(
        self, host: Host, token: str, *, lease: str = MANAGED_RECOVERY_LEASE
    ) -> bool:
        """Lease recovery by host identity, so siblings and replicas share one launch.

        *lease* names the kind of recovery, so a resume and a relaunch hold separate leases.
        """

        def write(session: Session) -> bool:
            row = session.get(
                SqlHost, (current_workspace_id(), host.host_id), with_for_update=True
            )
            if row is None or row.deleted_at is not None:
                raise ValueError(f"managed host {host.host_id!r} no longer exists")
            key = (current_workspace_id(), "__host_lifecycle__", f"{lease}:{host.host_id}")
            row_lease = session.get(SqlPreference, key)
            value = json.loads(row_lease.value) if row_lease is not None else {}
            if value.get("expires", 0) > now_epoch():
                return False
            if row.sandbox_id != host.sandbox_id:
                if value.get("workspace") and value.get("sandbox_id") == row.sandbox_id:
                    return False
                raise ValueError("Sandbox changed before recovery; retry with its current state")
            value = json.dumps(
                {"token": token, "expires": now_epoch() + _MANAGED_RECOVERY_LEASE_S}
            )
            if row_lease is None:
                session.add(
                    SqlPreference(workspace_id=key[0], user_id=key[1], key=key[2], value=value)
                )
            else:
                row_lease.value = value
            return True

        return run_write_transaction(self._lifecycle_session, "claim_managed_recovery", write)

    def update_managed_recovery(
        self,
        host_id: str,
        token: str,
        *,
        finished: bool = False,
        workspace: str | None = None,
        sandbox_id: str | None = None,
        lease: str = MANAGED_RECOVERY_LEASE,
    ) -> bool:
        """Renew or finish only this lease.

        A finished relaunch keeps its result for waiting siblings. Nothing reads a
        resume's result, so a finished resume deletes its lease row.
        """

        def write(session: Session) -> bool:
            host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            row = session.get(
                SqlPreference,
                (current_workspace_id(), "__host_lifecycle__", f"{lease}:{host_id}"),
            )
            if host is None or host.deleted_at is not None or row is None:
                return False
            value = json.loads(row.value)
            # A canceled heartbeat's database write can finish after completion.
            if value.get("token") != token or value.get("expires", 0) == 0:
                return False
            if finished and lease == MANAGED_RESUME_LEASE:
                session.delete(row)
                return True
            if finished:
                value.update(expires=0, workspace=workspace, sandbox_id=sandbox_id)
            else:
                value["expires"] = now_epoch() + _MANAGED_RECOVERY_LEASE_S
            row.value = json.dumps(value)
            return True

        return run_write_transaction(self._lifecycle_session, "update_managed_recovery", write)

    def managed_recovery_result(self, host_id: str) -> tuple[str, str] | None:
        with self._session("read_managed_recovery") as session:
            host = session.get(SqlHost, (current_workspace_id(), host_id))
            lease = session.get(
                SqlPreference,
                (current_workspace_id(), "__host_lifecycle__", "recovery:" + host_id),
            )
            if host is None or host.deleted_at is not None or lease is None:
                raise ValueError("Sandbox recovery is no longer available; retry the request")
            value = json.loads(lease.value)
            if value.get("workspace") and value.get("sandbox_id") == host.sandbox_id:
                return value["workspace"], value["sandbox_id"]
            if value.get("expires", 0) <= now_epoch():
                raise ValueError("Sandbox recovery failed or expired; retry the request")
            return None

    def replace_managed_host_sandbox(
        self,
        *,
        host_id: str,
        user_id: str,
        token: str,
        provider: str,
        sandbox_id: str,
        token_expires_at: int,
        recovery_token: str | None = None,
        expected_host: Host | None = None,
    ) -> Host | None:
        """Replace the sandbox generation backing an existing managed host.

        The row lock serializes replacement with :meth:`delete_host`. A missing
        result means full teardown already removed the durable host, so the
        caller must clean up the unregistered sandbox instead of recreating it.
        """
        now = now_epoch()
        token_hash = hash_host_launch_token(token)
        with self._lifecycle_session("replace_managed_host_sandbox") as session:
            require_active_account(session, user_id)
            existing = session.execute(
                select(SqlHost)
                .where(SqlHost.workspace_id == current_workspace_id(), SqlHost.host_id == host_id)
                .with_for_update()
            ).scalar_one_or_none()
            if existing is None:
                return None
            if expected_host is not None and (
                existing.sandbox_provider != expected_host.sandbox_provider
                or existing.sandbox_id != expected_host.sandbox_id
            ):
                raise ValueError("another launch replaced this sandbox generation")
            if existing.deleted_at is not None:
                return None
            if recovery_token is not None:
                lease = session.get(
                    SqlPreference,
                    (current_workspace_id(), "__host_lifecycle__", "recovery:" + host_id),
                )
                if lease is None or json.loads(lease.value).get("token") != recovery_token:
                    raise ValueError("managed recovery lease was superseded")
            require_active_account(session, user_id, generation=existing.account_generation)
            if existing.user_id != user_id:
                raise ValueError(
                    f"host {host_id!r} is registered to a different user; "
                    "refusing to re-credential it"
                )
            if (
                existing.terminating_sandbox_id is not None
                and existing.sandbox_provider != provider
            ):
                raise ValueError(
                    "cannot change managed sandbox provider while termination is pending"
                )
            if existing.terminating_sandbox_id == sandbox_id:
                raise ValueError(
                    f"sandbox {sandbox_id!r} is still pending termination; refusing to re-arm it"
                )
            existing.token_hash = token_hash
            existing.token_expires_at = token_expires_at
            existing.sandbox_provider = provider
            existing.sandbox_id = sandbox_id
            existing.status = encode_host_status("offline")
            existing.updated_at = now
            return _row_to_host(existing)

    def update_sandbox_id(
        self,
        host_id: str,
        *,
        expected_sandbox_id: str,
        expected_token: str,
        sandbox_id: str,
    ) -> Host | None:
        """Repoint a managed host's active generation at a provider-assigned id.

        Some providers assign the real sandbox id only at start (Lambda
        MicroVMs' ``run-microvm`` returns a ``microvmId`` that cannot be known at
        ``provision`` time). The launch registers the row against the reserved
        id, then calls this once ``start_host`` has surfaced the real one, so
        later terminate / resume key off the id the provider knows. The token
        fences the launch generation even when reservations reuse the same name.
        An identity-only write must preserve the last observed heartbeat.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param expected_sandbox_id: The id the caller registered, e.g. the
            reserved ``"managed-a1b2c3d4"``.
        :param expected_token: Raw launch token armed by this caller.
        :param sandbox_id: The provider-assigned id to persist.
        :returns: The updated host, or ``None`` when the host was deleted or its
            active generation no longer matches the expected id and token.
        """
        with self._lifecycle_session("update_host_sandbox_id") as session:
            row = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    SqlHost.sandbox_id == expected_sandbox_id,
                    SqlHost.token_hash == hash_host_launch_token(expected_token),
                    SqlHost.deleted_at.is_(None),
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            row.sandbox_id = sandbox_id
            return _row_to_host(row)

    def rearm_managed_host(
        self,
        host_id: str,
        *,
        sandbox_id: str,
        expected_updated_at: int,
        token: str,
        token_expires_at: int,
    ) -> Host | None:
        """Atomically re-arm the exact active generation before resuming it.

        The compare-and-update races against reaper detachment and tunnel
        heartbeats. Cleanup of a different, older generation does not block the
        active generation. A missing result means the caller's snapshot is no
        longer current and the provider must not be asked to resume that sandbox id.
        """
        return self._claim_managed_generation(
            "rearm_managed_host",
            host_id,
            sandbox_id=sandbox_id,
            expected_updated_at=expected_updated_at,
            values={
                "token_hash": hash_host_launch_token(token),
                "token_expires_at": token_expires_at,
                "status": encode_host_status("offline"),
                "updated_at": now_epoch(),
            },
        )

    def claim_managed_host_resume(
        self,
        host_id: str,
        *,
        sandbox_id: str,
        expected_updated_at: int,
    ) -> Host | None:
        """Claim the exact active generation for a resume that keeps its token.

        The same compare-and-update as :meth:`rearm_managed_host`, minus the
        token rotation or liveness changes, for providers whose resume restores
        the running host
        (``SandboxCapabilities.resume_preserves_host``). The thawed host still
        presents the launch token it was started with, so the stored hash and
        expiry must stay as they are or it can never re-authenticate.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param sandbox_id: The active sandbox id the caller read.
        :param expected_updated_at: The row's ``updated_at`` the caller read.
        :returns: The claimed host, or ``None`` when the caller's snapshot is no
            longer current (the provider must not be asked to resume it).
        """
        return self._claim_managed_generation(
            "claim_managed_host_resume",
            host_id,
            sandbox_id=sandbox_id,
            expected_updated_at=expected_updated_at,
            # A redundant resume need not reconnect an already-running host.
            # Preserve its heartbeats without manufacturing a fresh observation.
            values={"updated_at": SqlHost.updated_at},
        )

    def _claim_managed_generation(
        self,
        operation: str,
        host_id: str,
        *,
        sandbox_id: str,
        expected_updated_at: int,
        values: dict[str, object],
    ) -> Host | None:
        """Compare-and-update the active managed generation for a wake.

        :param operation: Session name for the transaction, e.g.
            ``"rearm_managed_host"``.
        :param host_id: Host identifier.
        :param sandbox_id: The active sandbox id the caller read.
        :param expected_updated_at: The row's ``updated_at`` the caller read.
        :param values: Columns to update; only a re-arm resets liveness.
        :returns: The updated host, or ``None`` when the snapshot is stale.
        """
        with self._lifecycle_session(operation) as session:
            snapshot = session.get(SqlHost, (current_workspace_id(), host_id))
            if snapshot is None:
                return None
            require_active_account(
                session, snapshot.user_id, generation=snapshot.account_generation
            )
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlHost)
                    .where(
                        SqlHost.workspace_id == current_workspace_id(),
                        SqlHost.host_id == host_id,
                        SqlHost.sandbox_id == sandbox_id,
                        SqlHost.updated_at == expected_updated_at,
                        SqlHost.sandbox_provider.is_not(None),
                        SqlHost.deleted_at.is_(None),
                        or_(
                            SqlHost.terminating_sandbox_id.is_(None),
                            SqlHost.terminating_sandbox_id != sandbox_id,
                        ),
                    )
                    .values(**values)
                ),
            )
            if result.rowcount != 1:
                return None
            row = session.get(SqlHost, (current_workspace_id(), host_id))
            return _row_to_host(row) if row is not None else None

    def resolve_launch_token(self, host_id: str, token: str) -> Host | None:
        """
        Resolve a launch token presented for *host_id* to its managed host.

        The host tunnel's auth path for managed hosts, whose endpoint is
        ``/hosts/{host_id}/tunnel`` — so the connecting peer names the
        host it claims to be, and the token proves the claim. The row is
        fetched by its ``(workspace_id, host_id)`` primary key and the
        stored SHA-256 digest is compared to the presented token's digest
        with :func:`hmac.compare_digest`, so the equality is constant-time
        and leaks no timing oracle on the raw token. Presenting a token
        for the wrong ``host_id`` fails closed: the named row's digest
        won't match. Expired tokens do not authenticate.

        :param host_id: The host the peer claims to be, from the tunnel
            path, e.g. ``"host_a1b2c3d4..."``.
        :param token: The raw token presented by the connecting host.
        :returns: The matching :class:`Host` whose token is unexpired,
            or ``None`` when the host is unknown, the token does not match,
            or the token is expired.
        """
        with self._session("resolve_launch_token") as session:
            row = session.execute(
                select(SqlHost).where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    SqlHost.deleted_at.is_(None),
                )
            ).scalar_one_or_none()
            # token_expires_at is written together with token_hash, so a
            # credentialled row always carries both; a row with either
            # cleared (external host, or a revoked credential) never
            # authenticates.
            if row is None or row.token_hash is None or row.token_expires_at is None:
                return None
            if not hmac.compare_digest(row.token_hash, hash_host_launch_token(token)):
                return None
            if row.token_expires_at < now_epoch():
                return None
            return _row_to_host(row)

    def admit_launch(
        self,
        host_id: str,
        session_id: str,
        owner: str | None,
        generation: str | None,
        allow_unbound: bool = False,
        transfer_from_host_id: str | None = None,
        *,
        require_account_owner: bool = False,
    ) -> None:
        """Order final launch authorization with account deletion across replicas.

        An authorized transfer may still carry the source host binding captured
        during resolution. Same-host restarts must not opt into this exception.
        Accounts deployments also require a live session owner able to mint
        runner credentials; other auth modes retain their own owner lifecycle.
        """

        def write(session: Session) -> None:
            owner_query = (
                session_account_owner_query()
                .where(SqlSessionPermission.conversation_id == session_id)
                .limit(1)
            )
            session_owner = (
                session.execute(owner_query).one_or_none() if require_account_owner else None
            )
            related = (
                {session_owner.session_owner: session_owner.session_generation}
                if session_owner is not None
                else None
            )
            require_active_account(session, owner, generation=generation, related_accounts=related)
            if require_account_owner and (
                session_owner is None
                or session.execute(owner_query.with_for_update()).one_or_none() != session_owner
            ):
                raise OmnigentError(
                    "session no longer has an active account owner", code=ErrorCode.UNAUTHORIZED
                )
            host = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if (
                host is None
                or host.deleted_at is not None
                or (owner is not None and host.user_id != owner)
            ):
                raise OmnigentError("host is no longer available", code=ErrorCode.UNAUTHORIZED)
            meta = session.execute(
                select(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == session_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if meta is None or (
                meta.host_id != host_id
                and not (allow_unbound and meta.host_id is None)
                and not (
                    transfer_from_host_id is not None and meta.host_id == transfer_from_host_id
                )
            ):
                raise OmnigentError(
                    "session is no longer bound to this host", code=ErrorCode.UNAUTHORIZED
                )
            if meta.inference_snapshot is not None and host.sandbox_provider is None:
                raise OmnigentError(
                    "This session has a saved sandbox inference profile. "
                    "Choose a managed sandbox host or start a new session to use this host.",
                    code=ErrorCode.INVALID_INPUT,
                )

        run_write_transaction(self._lifecycle_session, "admit_runner_launch", write)

    def delete_host(
        self, host_id: str, *, keep_if_bound: bool = False, expected_host: Host | None = None
    ) -> Host | None:
        """
        Logically delete a host and retain pending sandbox cleanup.

        The row is immediately hidden, its credential is revoked, and bound
        sessions are detached. Managed hosts with recorded sandbox ids remain
        as internal tombstones until provider cleanup succeeds; rows without
        cleanup work are physically deleted immediately. The row lock serializes
        deletion with managed-host generation replacement.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param keep_if_bound: Preserve the host while any conversation or retained
            task in this workspace remains bound to it, including archived sessions.
        :param expected_host: Refuse deletion if the sandbox generation has changed.
        :returns: The latest host snapshot, or ``None`` when absent or preserved.
        """

        def write(session: Session) -> Host | None:
            row = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            if expected_host is not None and (
                row.sandbox_provider != expected_host.sandbox_provider
                or row.sandbox_id != expected_host.sandbox_id
            ):
                return None
            if keep_if_bound and host_has_bindings_in_session(session, row):
                return None
            return delete_host_in_session(session, row)

        return run_write_transaction(self._lifecycle_session, "delete_host", write)

    def detach_stale_managed_sandbox(
        self,
        host_id: str,
        *,
        sandbox_id: str,
        expected_updated_at: int,
        expected_token: str | None = None,
    ) -> bool:
        """Atomically detach one stale generation before provider termination.

        The sandbox id and heartbeat timestamp form the stale snapshot. A
        reconnect, resume, or relaunch changes one of them and wins the race.
        Detachment revokes the old token immediately and leaves the cleanup id
        persisted for later retries.

        :param host_id: Durable managed host identifier.
        :param sandbox_id: Provider id of the stale active generation.
        :param expected_updated_at: Heartbeat timestamp observed by the sweep.
        :returns: ``True`` when that exact stale generation was detached.
        """
        with self._session("detach_stale_managed_sandbox") as session:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlHost)
                    .where(
                        SqlHost.workspace_id == current_workspace_id(),
                        SqlHost.host_id == host_id,
                        SqlHost.sandbox_id == sandbox_id,
                        SqlHost.updated_at == expected_updated_at,
                        SqlHost.sandbox_provider.is_not(None),
                        SqlHost.deleted_at.is_(None),
                        SqlHost.terminating_sandbox_id.is_(None),
                        SqlHost.token_hash == hash_host_launch_token(expected_token)
                        if expected_token
                        else true(),
                        SqlHost.status == encode_host_status("offline")
                        if expected_token
                        else true(),
                    )
                    .values(
                        token_hash=None,
                        token_expires_at=None,
                        sandbox_id=None,
                        terminating_sandbox_id=sandbox_id,
                        status=encode_host_status("offline"),
                    )
                ),
            )
            return result.rowcount == 1

    def mark_sandbox_terminated(
        self,
        host_id: str,
        *,
        sandbox_id: str,
    ) -> bool:
        """Clear one terminated sandbox id and remove an empty tombstone.

        Active ids may be cleared only after the host is logically deleted.
        Otherwise, the id must already be detached into the pending slot.

        :param host_id: Durable managed host identifier.
        :param sandbox_id: Exact provider id that was terminated.
        :returns: ``True`` when that recorded id was cleared.
        """
        with self._lifecycle_session("mark_sandbox_terminated") as session:
            row = session.execute(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return False

            if row.deleted_at is None:
                if row.terminating_sandbox_id != sandbox_id:
                    return False
                row.terminating_sandbox_id = None
                return True

            if sandbox_id not in {row.sandbox_id, row.terminating_sandbox_id}:
                return False
            if row.sandbox_id == sandbox_id:
                row.sandbox_id = None
            if row.terminating_sandbox_id == sandbox_id:
                row.terminating_sandbox_id = None
            if row.sandbox_id is None and row.terminating_sandbox_id is None:
                _delete_host_row(session, row)
            return True

    def revoke_launch_token(self, host_id: str) -> None:
        """
        Clear a managed host's launch credential, keeping the row.

        Relaunch-failure cleanup: a failed sandbox RELAUNCH must revoke
        the token it armed (the new sandbox never came up to use it)
        without deleting the durable host row — the session binding
        survives, and the next relaunch attempt re-arms a fresh token
        via :meth:`replace_managed_host_sandbox`. Contrast
        :meth:`delete_host`, which is full teardown. No-op when the row
        does not exist.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        """
        updated_at = now_epoch()

        def write(session: Session) -> None:
            row = session.execute(
                select(SqlHost).where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id == host_id,
                    SqlHost.deleted_at.is_(None),
                )
            ).scalar_one_or_none()
            if row is None:
                return
            row.token_hash = None
            row.token_expires_at = None
            row.updated_at = updated_at

        run_write_transaction(self._session_immediate, "revoke_launch_token", write)
