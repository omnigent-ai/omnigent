"""SQLAlchemy-backed project store."""

from __future__ import annotations

import builtins
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

import zstandard
from sqlalchemy import (
    LargeBinary,
    Select,
    asc,
    delete,
    literal,
    select,
    text,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Connection, CursorResult, Engine, RowMapping
from sqlalchemy.exc import NoSuchTableError, SQLAlchemyError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode, encode
from omnigent.db.db_models import (
    SqlHost,
    SqlPreference,
    SqlProject,
    SqlProjectSessionCleanupIntent,
    SqlProjectTicketCounter,
    current_workspace_id,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.project_store import (
    APPROVAL_MEMBERSHIP,
    FACTORY_CONFIG_KEY,
    ProjectOrderPreference,
    ProjectSessionCleanupIntent,
    ProjectStore,
    factory_config_enabled,
)
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH, ProjectAccessProvider
from omnigent.stores.project_store.factory_seal import (
    plain_config_length,
    stored_factory_settings,
)

# Max serialized length of a project's config blob. The value is persisted
# verbatim and reflected back on every read, so an unbounded blob is a mild
# storage/response-size amplifier on an otherwise cheap CRUD row. 64 KiB is far
# above any realistic set of default-session hints (a few short keys) while
# still capping abuse.
_CONFIG_MAX_SERIALIZED_LEN = 64 * 1024
_PROJECT_ORDER_KEY = "project_order"
_PREFERENCE_MAX_STORED_BYTES = 65535
_TICKET_NUMBER_INDEX = "uq_project_tickets_number"
_TICKET_NUMBER_INDEX_COLUMNS = ["workspace_id", "project_id", "number"]
_TICKET_COUNTER_COLUMNS = ["workspace_id", "project_id", "last_number"]
_TICKET_COUNTER_PRIMARY_KEY = ["workspace_id", "project_id"]
_TICKET_NUMBER_READINESS_RETRY_SECONDS = 60.0
# Ownership checks read candidate ids by primary key in batches of this size.
_ID_BATCH_SIZE = 500
_PROJECT_CLEANUP_INTENT_TTL_SECONDS = 30 * 24 * 60 * 60
_PROJECT_CLEANUP_INTENT_LEASE_SECONDS = 180
_PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE = 100
_CLEANUP_INTENT_READINESS_RETRY_SECONDS = 5.0


@dataclass
class _DeletionReadiness:
    tables: bool
    grants: bool
    numbers: bool | None


SchemaBind = Engine | Connection


def _ticket_number_readiness_retry_error() -> OmnigentError:
    return OmnigentError(
        "Ticket-number schema readiness is temporarily unavailable",
        code=ErrorCode.CONFLICT,
    )


def _column_type_sql(bind: SchemaBind, column: Mapping[str, Any]) -> str:
    return column["type"].compile(dialect=bind.dialect).upper()


def _is_default_index_option(name: str, value: Any, *, dialect_name: str) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (dict, list, tuple)) and not value:
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_using" and value == "prefix":
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_ops":
        return value == dict.fromkeys(_TICKET_NUMBER_INDEX_COLUMNS)
    return name.endswith("_using") and value == "btree"


def _postgres_number_index_ready(bind: SchemaBind) -> bool:
    server_version = bind.dialect.server_version_info
    nulls_not_distinct = "i.indnullsnotdistinct" if (server_version or ()) >= (15,) else "false"
    nulls_not_distinct_group = ", i.indnullsnotdistinct" if (server_version or ()) >= (15,) else ""

    def read(connection: Connection) -> RowMapping | None:
        return (
            connection.execute(
                text(
                    "SELECT i.indisvalid, i.indisready, i.indislive, i.indisunique, "
                    f"{nulls_not_distinct} AS indnullsnotdistinct, "
                    "am.amname AS access_method, "
                    "i.indpred IS NULL AS covers_all_rows, "
                    "i.indexprs IS NULL AS uses_plain_columns, "
                    "i.indnkeyatts = i.indnatts AS has_only_key_columns, "
                    "array_agg(a.attname ORDER BY k.ordinality) AS columns "
                    "FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_am am ON am.oid = c.relam "
                    "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, ordinality) "
                    "ON k.ordinality <= i.indnkeyatts "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                    "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                    "GROUP BY i.indisvalid, i.indisready, i.indislive, i.indisunique"
                    f"{nulls_not_distinct_group}, am.amname, i.indpred IS NULL, "
                    "i.indexprs IS NULL, i.indnkeyatts, i.indnatts"
                ),
                {"table": "project_tickets", "name": _TICKET_NUMBER_INDEX},
            )
            .mappings()
            .one_or_none()
        )

    if isinstance(bind, Engine):
        with bind.connect() as connection:
            row = read(connection)
    else:
        row = read(bind)
    if row is None:
        return False
    actual = (
        bool(row["indisvalid"]),
        bool(row["indisready"]),
        bool(row["indislive"]),
        bool(row["indisunique"]),
        bool(row["indnullsnotdistinct"]),
        row["access_method"],
        bool(row["covers_all_rows"]),
        bool(row["uses_plain_columns"]),
        bool(row["has_only_key_columns"]),
        list(row["columns"]),
    )
    expected = (
        True,
        True,
        True,
        True,
        False,
        "btree",
        True,
        True,
        True,
        _TICKET_NUMBER_INDEX_COLUMNS,
    )
    return actual == expected


def _mysql_number_index_ready(bind: SchemaBind) -> bool:
    def read(connection: Connection) -> str | None:
        return connection.scalar(
            text(
                "SELECT IS_VISIBLE FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "AND index_name = :name"
            ),
            {"table": "project_tickets", "name": _TICKET_NUMBER_INDEX},
        )

    if isinstance(bind, Engine):
        with bind.connect() as connection:
            visible = read(connection)
    else:
        visible = read(bind)
    return visible == "YES"


def _cockroach_number_index_ready(bind: SchemaBind) -> bool:
    def read(connection: Connection) -> bool | None:
        return connection.scalar(
            text(
                "SELECT visible FROM [SHOW INDEXES FROM project_tickets] "
                "WHERE index_name = :name LIMIT 1"
            ),
            {"name": _TICKET_NUMBER_INDEX},
        )

    if isinstance(bind, Engine):
        with bind.connect() as connection:
            visible = read(connection)
    else:
        visible = read(bind)
    return visible is True


def _ticket_number_schema_ready(bind: SchemaBind, *, raise_on_sql_error: bool = False) -> bool:
    """Return whether every additive ticket-number object is usable."""
    with query_name_scope("omnigent.project_store.inspect_ticket_number_schema"):
        return _ticket_number_schema_ready_named(
            bind,
            raise_on_sql_error=raise_on_sql_error,
        )


def _ticket_number_schema_ready_named(
    bind: SchemaBind, *, raise_on_sql_error: bool = False
) -> bool:
    """Return whether every additive ticket-number object is usable."""
    try:
        inspector = sa_inspect(bind)
        ticket_columns = {
            column["name"]: column for column in inspector.get_columns("project_tickets")
        }
        number = ticket_columns.get("number")
        expected_bigint = "INTEGER" if bind.dialect.name == "cockroachdb" else "BIGINT"
        if number is None or (
            _column_type_sql(bind, number),
            bool(number["nullable"]),
            number["default"],
            number.get("computed"),
            number.get("identity"),
        ) != (expected_bigint, True, None, None, None):
            return False

        indexes = [
            index
            for index in inspector.get_indexes("project_tickets")
            if index["name"] == _TICKET_NUMBER_INDEX
        ]
        if len(indexes) != 1:
            return False
        index = indexes[0]
        has_nondefault_options = any(
            not _is_default_index_option(name, value, dialect_name=bind.dialect.name)
            for name, value in (index.get("dialect_options") or {}).items()
        )
        column_sorting = index.get("column_sorting") or {}
        if bind.dialect.name == "cockroachdb":
            default_sorting = dict.fromkeys(_TICKET_NUMBER_INDEX_COLUMNS, ("nulls_first",))
            has_nondefault_options = has_nondefault_options or column_sorting not in (
                {},
                default_sorting,
            )
        else:
            has_nondefault_options = has_nondefault_options or bool(column_sorting)
        if (
            list(index["column_names"]),
            bool(index["unique"]),
            has_nondefault_options,
            bool(index.get("include_columns")),
        ) != (_TICKET_NUMBER_INDEX_COLUMNS, True, False, False):
            return False
        if bind.dialect.name == "mysql" and not _mysql_number_index_ready(bind):
            return False
        if bind.dialect.name == "cockroachdb" and not _cockroach_number_index_ready(bind):
            return False
        if bind.dialect.name == "postgresql" and not _postgres_number_index_ready(bind):
            return False

        counter_columns = inspector.get_columns("project_ticket_counters")
        if [column["name"] for column in counter_columns] != _TICKET_COUNTER_COLUMNS:
            return False
        expected_types = {
            "workspace_id": _column_type_sql(bind, ticket_columns["workspace_id"]),
            "project_id": _column_type_sql(bind, ticket_columns["project_id"]),
            "last_number": expected_bigint,
        }
        for column in counter_columns:
            if (
                _column_type_sql(bind, column),
                bool(column["nullable"]),
                column["default"],
                column.get("computed"),
                column.get("identity"),
            ) != (expected_types[column["name"]], False, None, None, None):
                return False
        if (
            inspector.get_pk_constraint("project_ticket_counters")["constrained_columns"]
            != _TICKET_COUNTER_PRIMARY_KEY
        ):
            return False
        return not any(
            checks
            for checks in (
                inspector.get_indexes("project_ticket_counters"),
                inspector.get_unique_constraints("project_ticket_counters"),
                inspector.get_foreign_keys("project_ticket_counters"),
                inspector.get_check_constraints("project_ticket_counters"),
            )
        )
    except NoSuchTableError:
        return False
    except SQLAlchemyError:
        if raise_on_sql_error:
            raise
        return False
    except (KeyError, TypeError, ValueError):
        return False


def _ticket_counter_storage_exists(bind: SchemaBind, *, raise_on_sql_error: bool = False) -> bool:
    """Return whether final deletion must remove a ticket counter row."""
    try:
        with query_name_scope("omnigent.project_store.inspect_ticket_counter_storage"):
            return sa_inspect(bind).has_table("project_ticket_counters")
    except SQLAlchemyError:
        if raise_on_sql_error:
            raise
        return False


def encode_config(
    config: dict[str, Any] | None, *, seal: bool = True, enforce_limit: bool = True
) -> str | None:
    """Pack a project's config dict into a compact JSON blob for storage.

    An empty or ``None`` config stores SQL ``NULL`` rather than ``"{}"``, so
    "no defaults" is one canonical representation.

    The limit applies to the plain config and to the stored form. A sealed Factory
    part is measured without opening it. With *seal* false, a plain Factory part is
    stored as it is, so lifecycle and generic writes never reach the cipher.

    :param config: The config object, or ``None``.
    :param seal: Whether a plain Factory part is sealed, if a cipher is registered.
    :param enforce_limit: Whether the size limits apply. Lifecycle flag writes pass
        false, so deleting or cleaning up a project works at the limit.
    :returns: Compact JSON object string, or ``None`` when empty.
    :raises OmnigentError: ``INVALID_INPUT`` if the plain or stored form exceeds
        :data:`_CONFIG_MAX_SERIALIZED_LEN`.
    """
    if not config:
        return None
    plain_length = plain_config_length(config) if enforce_limit else 0
    if enforce_limit:
        _check_config_size(plain_length)
    factory = config.get(FACTORY_CONFIG_KEY)
    if seal and isinstance(factory, dict):
        stored = stored_factory_settings(factory)
        if stored is not factory:
            config = {**config, FACTORY_CONFIG_KEY: stored}
    blob = json.dumps(config, separators=(",", ":"))
    if enforce_limit:
        _check_sealed_config_size(len(blob), plain_length)
    return blob


def _check_config_size(length: int) -> None:
    if length > _CONFIG_MAX_SERIALIZED_LEN:
        raise OmnigentError(
            f"project config too large ({length} bytes; max {_CONFIG_MAX_SERIALIZED_LEN})",
            code=ErrorCode.INVALID_INPUT,
        )


class SealedConfigTooLargeError(OmnigentError):
    """A config whose plain text fits, but whose sealed form is over the limit.

    The plain size and the limit ride on the error, so callers can word their own
    refusal without parsing the message.
    """

    def __init__(self, plain_length: int, limit: int) -> None:
        self.plain_length = plain_length
        self.limit = limit
        super().__init__(
            f"project config too large: {plain_length:,} bytes of settings as plain text, "
            f"which is over the {limit:,}-byte limit once encrypted",
            code=ErrorCode.INVALID_INPUT,
        )


def _check_sealed_config_size(stored_length: int, plain_length: int) -> None:
    """Refuse a config whose plain text fits but whose stored, sealed form does not."""
    if stored_length > _CONFIG_MAX_SERIALIZED_LEN:
        raise SealedConfigTooLargeError(plain_length, _CONFIG_MAX_SERIALIZED_LEN)


def decode_config(raw: str | None) -> dict[str, Any]:
    """Unpack the stored ``config`` blob to a dict (``{}`` when unset).

    Defensive against a non-object blob: the encode path only ever writes JSON
    objects, but a future writer or a manual DB edit could store a scalar/array,
    which would otherwise flow back as a non-dict. Coerce anything that isn't a
    dict to ``{}`` so callers can always treat config as a mapping.

    A sealed ``factory`` value is returned as stored. Read its settings with
    ``factory_settings`` so that only callers that need them open the seal.

    :param raw: The stored JSON blob, or ``None``.
    :returns: The decoded object, or an empty dict when ``NULL`` / empty / non-object.
    """
    if not raw:
        return {}
    decoded = json.loads(raw)
    return decoded if isinstance(decoded, dict) else {}


_FACTORY_KEYS = (FACTORY_CONFIG_KEY, APPROVAL_MEMBERSHIP)


def _without_factory(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """*config* without the reserved Factory namespace, which only the Factory module writes."""
    if not config:
        return config
    return {key: value for key, value in config.items() if key not in _FACTORY_KEYS}


def owner_page_statement(
    dialect_name: str,
    *,
    user_id: str | None,
    limit: int | None,
    after: tuple[int, str] | None,
) -> Select[tuple[SqlProject]]:
    """Select the owner's projects after ``(created_at, id)``, up to ``limit`` if given.

    Seeks ``ix_projects_user_id`` on ``(workspace_id, user_id)`` and walks it in
    ``created_at, id`` order, so a limited page examines ``O(limit)`` rows.
    """
    stmt = (
        select(SqlProject)
        .where(SqlProject.workspace_id == current_workspace_id())
        .where(SqlProject.user_id == user_id)
    )
    if after is not None:
        stmt = stmt.where(
            keyset_after(dialect_name, (SqlProject.created_at, SqlProject.id), after)
        )
    stmt = stmt.order_by(asc(SqlProject.created_at), asc(SqlProject.id))
    return stmt if limit is None else stmt.limit(limit)


def project_entity(row: SqlProject) -> Project:
    """
    Convert a :class:`SqlProject` ORM row to a :class:`Project`.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`Project` dataclass instance.
    """
    return Project(
        id=row.id,
        name=row.name,
        user_id=row.user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        config=decode_config(row.config),
    )


def _encode_order(preference: ProjectOrderPreference) -> str:
    """Serialize an order only if its compressed frame fits a MySQL BLOB."""
    serialized = json.dumps(preference, separators=(",", ":"))
    stored = encode(serialized)
    assert stored is not None
    if len(stored) > _PREFERENCE_MAX_STORED_BYTES:
        raise OmnigentError("Project order is too large to save", code=ErrorCode.INVALID_INPUT)
    return serialized


def _decode_order(raw: bytes | str | memoryview | None) -> ProjectOrderPreference:
    """Keep invalid preferences from breaking project discovery."""
    default: ProjectOrderPreference = {"sort_mode": "alphabetical", "ordered_project_ids": None}
    if raw is None:
        return default
    try:
        # The 10,000-ID API limit serializes to under 400 KiB, including legacy spacing.
        decoded = json.loads(decode(raw, max_decoded_bytes=512 * 1024) or "null")
        # The original format stored only the manual ID array.
        if isinstance(decoded, list):
            decoded = {"sort_mode": "manual", "ordered_project_ids": decoded}
        if not isinstance(decoded, dict) or decoded.get("sort_mode") not in (
            "alphabetical",
            "manual",
        ):
            return default
        ids = decoded.get("ordered_project_ids")
        if ids is None:
            return default
        if (
            not isinstance(ids, list)
            or len(ids) > 10000
            or any(
                not isinstance(id, str) or re.fullmatch("[0-9a-f]{32}", id) is None for id in ids
            )
        ):
            return default
        return {
            "sort_mode": decoded["sort_mode"],
            "ordered_project_ids": list(dict.fromkeys(ids)),
        }
    except (ValueError, RecursionError, zstandard.ZstdError):
        return default


class SqlAlchemyProjectStore(ProjectStore):
    """
    SQLAlchemy-backed implementation of :class:`ProjectStore`.

    Persists projects in a relational database via the SQLAlchemy ORM. Every
    query is scoped by ``workspace_id`` (tenant partition) and ``user_id``
    (projects are owner-private).
    """

    def __init__(
        self,
        storage_location: str,
        *,
        schema_policy: SchemaPolicy = "create",
        access_provider: ProjectAccessProvider | None = None,
        factory_tables_ready: Callable[[], bool] | None = None,
        sql_grants_ready: Callable[[], bool] | None = None,
        ticket_numbers_ready: Callable[[], bool] | None = None,
    ) -> None:
        """
        Initialize the SQLAlchemy project store.

        Creates or reuses a SQLAlchemy engine and session factory for the given
        database URI.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///chat.db"``.
        :param access_provider: Cleans up grants during deletion; defaults to SQL shares.
            Server registration replaces this with its registered provider.
        :param factory_tables_ready: Whether deletion may touch Factory tables, read
            on each delete. None always permits them.
        :param sql_grants_ready: Whether historical SQL grants and member markers
            may be cleaned up. None follows factory_tables_ready. A deployment
            without SQL share tables must supply a predicate that returns False.
        :param ticket_numbers_ready: Whether the additive ticket-number column,
            unique index and counter table are ready. None detects them lazily,
            retries failures, and caches only success.
        """
        super().__init__(storage_location)
        self._access_provider = access_provider
        self._factory_tables_ready = factory_tables_ready or (lambda: True)
        self._sql_grants_ready = sql_grants_ready
        self._ticket_numbers_ready = ticket_numbers_ready
        self._session_cleanup_intents_enabled: Callable[[], bool] = lambda: True
        self._cleanup_intents_ready_cache = False
        self._cleanup_intents_retry_at = 0.0
        self._cleanup_intents_readiness_lock = threading.Lock()
        self._ticket_numbers_ready_cache: bool | None = None
        self._ticket_numbers_retry_at = 0.0
        self._ticket_numbers_last_error = False
        self._ticket_numbers_readiness_lock = threading.Lock()
        self._monotonic = time.monotonic
        self._deletion_readiness: ContextVar[_DeletionReadiness | None] = ContextVar(
            "project_deletion_readiness", default=None
        )
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.project_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.project_store",
            immediate=True,
        )

    def set_access_provider(self, provider: ProjectAccessProvider) -> None:
        self._access_provider = provider

    def set_session_cleanup_intents_enabled(self, enabled: Callable[[], bool]) -> None:
        """Use the live Factory background gate before touching cleanup intents."""
        self._session_cleanup_intents_enabled = enabled

    def session_cleanup_intents_enabled(self) -> bool:
        return self._session_cleanup_intents_enabled()

    def session_cleanup_intent_tables_ready(self, connection: Connection | None = None) -> bool:
        """Check for the intent migration before using its table, caching success."""
        if self._cleanup_intents_ready_cache:
            return True
        with self._cleanup_intents_readiness_lock:
            if self._cleanup_intents_ready_cache:
                return True
            now = self._monotonic()
            if now < self._cleanup_intents_retry_at:
                return False
            try:
                bind = self._engine if connection is None else connection
                ready = sa_inspect(bind).has_table("project_session_cleanup_intents")
            except SQLAlchemyError:
                ready = False
            if ready:
                self._cleanup_intents_ready_cache = True
            else:
                self._cleanup_intents_retry_at = now + _CLEANUP_INTENT_READINESS_RETRY_SECONDS
            return ready

    def factory_tables_ready(self) -> bool:
        """Return the current readiness, or this deletion's saved decision."""
        ready = self._deletion_readiness.get()
        return self._factory_tables_ready() if ready is None else ready.tables

    def sql_grants_ready(self) -> bool:
        """Return SQL-grant readiness, or this deletion's saved decision."""
        ready = self._deletion_readiness.get()
        if ready is not None:
            return ready.grants
        return (
            self.factory_tables_ready()
            if self._sql_grants_ready is None
            else self._sql_grants_ready()
        )

    def ticket_numbers_ready(
        self,
        connection: Connection | None = None,
        *,
        raise_on_sql_error: bool = False,
    ) -> bool:
        """Detect lazily, caching only a successful additive-schema validation."""
        ready = self._deletion_readiness.get()
        if not self.factory_tables_ready():
            if ready is not None:
                ready.numbers = False
            return False
        if ready is not None and ready.numbers is not None:
            return ready.numbers
        with self._ticket_numbers_readiness_lock:
            if self._ticket_numbers_ready_cache:
                numbers_ready = True
            else:
                now = self._monotonic()
                if now < self._ticket_numbers_retry_at:
                    if raise_on_sql_error and self._ticket_numbers_last_error:
                        raise _ticket_number_readiness_retry_error()
                    numbers_ready = False
                else:
                    try:
                        numbers_ready = bool(
                            self._ticket_numbers_ready()
                            if self._ticket_numbers_ready is not None
                            else self._detect_ticket_numbers_ready(
                                connection=connection,
                                raise_on_sql_error=True,
                            )
                        )
                    except SQLAlchemyError as exc:
                        self._ticket_numbers_retry_at = (
                            now + _TICKET_NUMBER_READINESS_RETRY_SECONDS
                        )
                        self._ticket_numbers_last_error = True
                        if raise_on_sql_error:
                            raise _ticket_number_readiness_retry_error() from exc
                        numbers_ready = False
                    else:
                        self._ticket_numbers_last_error = False
                        if numbers_ready:
                            self._ticket_numbers_ready_cache = True
                        else:
                            self._ticket_numbers_retry_at = (
                                now + _TICKET_NUMBER_READINESS_RETRY_SECONDS
                            )
        if ready is not None:
            ready.numbers = numbers_ready
        return numbers_ready

    def _detect_ticket_numbers_ready(
        self,
        connection: Connection | None = None,
        *,
        raise_on_sql_error: bool = False,
    ) -> bool:
        """Validate the additive schema when a Factory path first needs it."""
        return _ticket_number_schema_ready(
            self._engine if connection is None else connection,
            raise_on_sql_error=raise_on_sql_error,
        )

    def _ticket_counter_ready_for_delete(self, connection: Connection) -> bool:
        """Check counter storage inside the destructive transaction."""
        if self._ticket_numbers_ready is not None:
            try:
                return bool(self._ticket_numbers_ready())
            except SQLAlchemyError as exc:
                raise _ticket_number_readiness_retry_error() from exc
        if self._ticket_numbers_ready_cache:
            return True
        try:
            return _ticket_counter_storage_exists(connection, raise_on_sql_error=True)
        except SQLAlchemyError as exc:
            raise _ticket_number_readiness_retry_error() from exc

    @contextmanager
    def project_deletion_scope(self) -> Iterator[None]:
        """Share readiness decisions across the route and its worker-thread calls."""
        ready = self._deletion_readiness.get()
        if ready is None:
            tables_ready = self.factory_tables_ready()
            grants_ready = (
                tables_ready if self._sql_grants_ready is None else self.sql_grants_ready()
            )
            ready = _DeletionReadiness(
                tables=tables_ready,
                grants=grants_ready,
                numbers=False if not tables_ready else None,
            )
        token = self._deletion_readiness.set(ready)
        try:
            yield
        finally:
            self._deletion_readiness.reset(token)

    def _name_taken(
        self,
        session: Session,
        *,
        user_id: str | None,
        name: str,
        exclude_id: str | None,
    ) -> bool:
        """Return whether ``user_id`` already has a project named ``name``.

        The sole enforcement point for per-owner name uniqueness: there is no
        unique index behind it (see ``SqlProject.__table_args__``). Being a
        check-then-write, it cannot close the concurrency window — two
        simultaneous creates or renames to the same name can both land.

        Known limitation: ``name`` is not in ``ix_projects_user_id``, so a miss
        still examines every one of the owner's projects; ``LIMIT 1`` only stops
        a hit early. Only create and rename run this probe.

        :param session: The active SQLAlchemy session.
        :param user_id: The owner scope.
        :param name: The candidate name.
        :param exclude_id: A project id to exclude (the row being renamed).
        :returns: ``True`` if another of the owner's projects has this name.
        """
        stmt = select(SqlProject.id).where(
            SqlProject.workspace_id == current_workspace_id(),
            SqlProject.user_id == user_id,
            SqlProject.name == name,
        )
        if exclude_id is not None:
            stmt = stmt.where(SqlProject.id != exclude_id)
        return session.execute(stmt.limit(1)).first() is not None

    def create(
        self,
        project_id: str,
        name: str,
        user_id: str | None,
        config: dict[str, Any] | None = None,
    ) -> Project:
        """Insert a new, empty project.

        Rejects a name the owner already uses via the ``_name_taken`` pre-check.
        That check is the only guard — no unique index backs it — so a
        concurrent create of the same name can slip through; see
        ``SqlProject.__table_args__`` for why that is acceptable.
        """
        created_at = now_epoch()
        encoded_config = encode_config(_without_factory(config))

        def write(session: Session) -> Project:
            require_active_account(session, user_id)
            if self._name_taken(session, user_id=user_id, name=name, exclude_id=None):
                raise OmnigentError(
                    f"A project named {name!r} already exists",
                    code=ErrorCode.ALREADY_EXISTS,
                )
            row = SqlProject(
                id=project_id,
                name=name,
                user_id=user_id,
                created_at=created_at,
                updated_at=None,
                config=encoded_config,
            )
            session.add(row)
            session.flush()
            return project_entity(row)

        return run_write_transaction(self._session_immediate, "insert_project", write)

    def get(self, project_id: str, *, user_id: str | None) -> Project | None:
        """Return an owned project by id, or ``None`` if not found."""
        with self._session("select_project_by_id") as session:
            row = session.get(SqlProject, (current_workspace_id(), project_id))
            if row is None or row.user_id != user_id:
                return None
            return project_entity(row)

    def get_for_access(self, project_ids: Sequence[str]) -> dict[str, Project]:
        """Up to ``MAX_LEVELS_BATCH`` projects by id, whoever owns them. See base class."""
        if len(project_ids) > MAX_LEVELS_BATCH:
            raise ValueError(f"at most {MAX_LEVELS_BATCH} project ids per call")
        if not project_ids:
            return {}
        stmt = select(SqlProject).where(
            SqlProject.workspace_id == current_workspace_id(),
            SqlProject.id.in_(list(dict.fromkeys(project_ids))),
        )
        with self._session("select_projects_for_access") as session:
            return {row.id: project_entity(row) for row in session.scalars(stmt)}

    def _select_page(
        self,
        session: Session,
        *,
        user_id: str | None,
        limit: int | None,
        after: tuple[int, str] | None,
    ) -> builtins.list[SqlProject]:
        """Read the owner's rows after ``(created_at, id)``, up to ``limit`` if given."""
        stmt = owner_page_statement(
            self._engine.dialect.name, user_id=user_id, limit=limit, after=after
        )
        return list(session.execute(stmt).scalars())

    def list(self, *, user_id: str | None) -> builtins.list[Project]:
        """List every owned project by ``created_at, id``; ``list_page`` is the bounded read."""
        with self._session("list_projects") as session:
            rows = self._select_page(session, user_id=user_id, limit=None, after=None)
            return [project_entity(row) for row in rows]

    def get_many(
        self, project_ids: Sequence[str], *, user_id: str | None
    ) -> builtins.list[Project]:
        """Owned projects among ``project_ids``, read by primary key in capped batches."""
        unique_ids = list(dict.fromkeys(project_ids))
        rows: builtins.list[SqlProject] = []
        with self._session("select_owned_projects_by_id") as session:
            for start in range(0, len(unique_ids), _ID_BATCH_SIZE):
                rows.extend(
                    session.scalars(
                        select(SqlProject).where(
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.id.in_(unique_ids[start : start + _ID_BATCH_SIZE]),
                            SqlProject.user_id == user_id,
                        )
                    )
                )
        rows.sort(key=lambda row: (row.created_at, row.id))
        return [project_entity(row) for row in rows]

    def list_page(
        self, *, user_id: str | None, limit: int, after_id: str | None = None
    ) -> tuple[builtins.list[Project], bool]:
        """Return a ``(created_at, id)`` keyset page served by ``ix_projects_user_id``."""
        if limit < 1:
            raise ValueError("limit must be positive")
        with self._session("list_projects_page") as session:
            after: tuple[int, str] | None = None
            if after_id is not None:
                row = session.get(SqlProject, (current_workspace_id(), after_id))
                if row is None or row.user_id != user_id:
                    raise ValueError("after must be the id of one of your projects")
                after = (row.created_at, row.id)
            rows = self._select_page(session, user_id=user_id, limit=limit + 1, after=after)
            return [project_entity(row) for row in rows[:limit]], len(rows) > limit

    def update(
        self,
        project_id: str,
        *,
        user_id: str | None,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        expected_runtime_config: dict[str, Any] | None = None,
    ) -> Project | None:
        """Update mutable fields of an owned project.

        ``None`` leaves a field unchanged. Returns ``None`` if the project does
        not exist or is not owned by ``user_id``. A ``config`` of ``{}`` clears
        the stored defaults (distinct from ``None`` = leave unchanged). A new
        ``config`` keeps the stored Factory settings (:data:`FACTORY_CONFIG_KEY`).

        A rename re-checks ``_name_taken``, which — as on ``create`` — is the
        only uniqueness guard, so concurrent renames to the same name can both
        land.
        """
        client_config = _without_factory(config)
        # Size-check the client's part before the transaction.
        encode_config(client_config)
        updated_at = now_epoch()

        def write(session: Session) -> Project | None:
            require_active_account(session, user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None or row.user_id != user_id:
                return None
            stored_config = decode_config(row.config)
            if expected_runtime_config is not None and _runtime_config_state(
                stored_config
            ) != _runtime_config_state(expected_runtime_config):
                raise OmnigentError(
                    "Project settings changed; reload and try again",
                    code=ErrorCode.CONFLICT,
                )
            changed = False
            if name is not None and row.name != name:
                if self._name_taken(session, user_id=user_id, name=name, exclude_id=project_id):
                    raise OmnigentError(
                        f"A project named {name!r} already exists",
                        code=ErrorCode.ALREADY_EXISTS,
                    )
                row.name = name
                changed = True
            if client_config is not None:
                full_config = {
                    **client_config,
                    **{key: stored_config[key] for key in _FACTORY_KEYS if key in stored_config},
                }
                encoded_config = encode_config(full_config, seal=False)
                if row.config != encoded_config:
                    row.config = encoded_config
                    changed = True
            if changed:
                row.updated_at = updated_at
            session.flush()
            return project_entity(row)

        return run_write_transaction(self._session_immediate, "update_project", write)

    def delete(self, project_id: str, *, user_id: str | None) -> bool:
        """Delete an owned project. Idempotent; returns ``False`` if not found."""

        def write(session: Session) -> bool | str:
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None or row.user_id != user_id:
                return False
            project_config = decode_config(row.config)
            factory_enabled = FACTORY_CONFIG_KEY in project_config
            factory_project_enabled = factory_config_enabled(project_config)
            factory_tables_ready = self.factory_tables_ready()
            ticket_counter_ready = (
                self._ticket_counter_ready_for_delete(session.connection())
                if factory_enabled and factory_tables_ready
                else False
            )
            if factory_enabled and factory_tables_ready:
                from omnigent.factory.identity_store import delete_project_identities_batch
                from omnigent.factory.seen import seen_key
                from omnigent.factory.share_provider import (
                    DELETE_BATCH as SHARE_DELETE_BATCH,
                )
                from omnigent.factory.share_provider import delete_project_shares_batch
                from omnigent.factory.ticket_store import DELETE_BATCH, count_project_tickets

                remaining = count_project_tickets(session, project_id, limit=1)
                if remaining:
                    raise OmnigentError(
                        "Delete this project's tickets first",
                        code=ErrorCode.CONFLICT,
                    )
                # Factory writers hold this same parent lock until their inserts commit.
                if delete_project_identities_batch(session, project_id) == DELETE_BATCH:
                    raise OmnigentError(
                        "Project identity cleanup is incomplete; try deleting it again",
                        code=ErrorCode.CONFLICT,
                    )
                # Grants may remain from before the registered provider changed.
                if (
                    self.sql_grants_ready()
                    and delete_project_shares_batch(session, project_id) == SHARE_DELETE_BATCH
                ):
                    return "share"
                cleanup = getattr(self._access_provider, "cleanup_project_grants", None)
                if cleanup is not None and not cleanup(project_entity(row), session=session):
                    # Commit this batch before asking the caller to retry deletion.
                    return "share"
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == (user_id or RESERVED_USER_LOCAL),
                        SqlPreference.key == seen_key(project_id),
                    )
                )
            if factory_enabled and ticket_counter_ready:
                session.execute(
                    delete(SqlProjectTicketCounter).where(
                        SqlProjectTicketCounter.workspace_id == current_workspace_id(),
                        SqlProjectTicketCounter.project_id == project_id,
                    )
                )
            if (
                factory_project_enabled
                and factory_tables_ready
                and self.session_cleanup_intents_enabled()
            ):
                if not self.session_cleanup_intent_tables_ready(session.connection()):
                    return "session"
                intent_keys = session.execute(
                    select(
                        SqlProjectSessionCleanupIntent.host_id,
                        SqlProjectSessionCleanupIntent.session_id,
                    )
                    .where(
                        SqlProjectSessionCleanupIntent.workspace_id == current_workspace_id(),
                        SqlProjectSessionCleanupIntent.project_id == project_id,
                    )
                    .order_by(
                        SqlProjectSessionCleanupIntent.host_id,
                        SqlProjectSessionCleanupIntent.session_id,
                    )
                    .limit(_PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE + 1)
                ).all()
                if intent_keys:
                    session.execute(
                        delete(SqlProjectSessionCleanupIntent).where(
                            SqlProjectSessionCleanupIntent.workspace_id == current_workspace_id(),
                            SqlProjectSessionCleanupIntent.project_id == project_id,
                            tuple_(
                                SqlProjectSessionCleanupIntent.host_id,
                                SqlProjectSessionCleanupIntent.session_id,
                            ).in_(intent_keys[:_PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE]),
                        )
                    )
                if len(intent_keys) > _PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE:
                    return "session"
            session.delete(row)
            return True

        with self.project_deletion_scope():
            outcome = run_write_transaction(self._session_immediate, "delete_project", write)
        if isinstance(outcome, str):
            raise OmnigentError(
                f"Project {outcome} cleanup is incomplete; try deleting it again",
                code=ErrorCode.CONFLICT,
                fields={"retryable": True},
            )
        return outcome

    def record_session_cleanup_intent(
        self,
        project_id: str,
        host_id: str,
        session_id: str,
        *,
        owner_user_id: str | None,
    ) -> bool:
        """Persist and signal family work while the caller owns the project and host exists.

        A missing or deleted host is retried by the owner after the host registers again.
        """
        now = now_epoch()

        def write(session: Session) -> bool:
            project = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if (
                project is None
                or project.user_id != owner_user_id
                or not factory_config_enabled(decode_config(project.config))
            ):
                return False
            if not self.session_cleanup_intent_tables_ready(session.connection()):
                raise OmnigentError(
                    "Session cleanup is temporarily unavailable",
                    code=ErrorCode.CONFLICT,
                    fields={"retryable": True},
                )
            host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            if host is None or host.deleted_at is not None:
                return False
            intent_id = (current_workspace_id(), project_id, host_id, session_id)
            intent = session.get(SqlProjectSessionCleanupIntent, intent_id, with_for_update=True)
            if intent is None:
                session.add(
                    SqlProjectSessionCleanupIntent(
                        workspace_id=current_workspace_id(),
                        project_id=project_id,
                        host_id=host_id,
                        session_id=session_id,
                        owner_user_id=owner_user_id,
                        created_at=now,
                        available_at=now,
                    )
                )
            elif intent.created_at < now - _PROJECT_CLEANUP_INTENT_TTL_SECONDS:
                intent.owner_user_id = owner_user_id
                intent.created_at = now
                intent.available_at = now
                intent.lease_token = None
            host.project_session_cleanup_generation = secrets.token_hex(16)
            return True

        return run_write_transaction(
            self._session_immediate, "record_project_session_cleanup_intent", write
        )

    def claim_session_cleanup_intent(
        self,
        host_id: str,
        *,
        workspace_id: int,
        now: int | None = None,
    ) -> ProjectSessionCleanupIntent | None:
        """Claim one unexpired family intent for a live host, with a bounded lease."""
        claimed_at = now_epoch() if now is None else now
        cutoff = claimed_at - _PROJECT_CLEANUP_INTENT_TTL_SECONDS
        if not self.session_cleanup_intent_tables_ready():
            return None
        with self._session("peek_project_session_cleanup_intents") as session:
            has_work = session.scalar(
                select(literal(1))
                .select_from(SqlProjectSessionCleanupIntent)
                .where(
                    SqlProjectSessionCleanupIntent.workspace_id == workspace_id,
                    SqlProjectSessionCleanupIntent.host_id == host_id,
                    SqlProjectSessionCleanupIntent.available_at <= claimed_at,
                )
                .order_by(
                    SqlProjectSessionCleanupIntent.available_at,
                    SqlProjectSessionCleanupIntent.project_id,
                    SqlProjectSessionCleanupIntent.session_id,
                )
                .limit(1)
            )
        if has_work is None:
            return None

        def write(session: Session) -> ProjectSessionCleanupIntent | None:
            expired_keys = session.execute(
                select(
                    SqlProjectSessionCleanupIntent.project_id,
                    SqlProjectSessionCleanupIntent.session_id,
                )
                .where(
                    SqlProjectSessionCleanupIntent.workspace_id == workspace_id,
                    SqlProjectSessionCleanupIntent.host_id == host_id,
                    SqlProjectSessionCleanupIntent.created_at < cutoff,
                )
                .order_by(
                    SqlProjectSessionCleanupIntent.created_at,
                    SqlProjectSessionCleanupIntent.project_id,
                    SqlProjectSessionCleanupIntent.session_id,
                )
                .limit(_PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE + 1)
            ).all()
            if expired_keys:
                session.execute(
                    delete(SqlProjectSessionCleanupIntent).where(
                        SqlProjectSessionCleanupIntent.workspace_id == workspace_id,
                        SqlProjectSessionCleanupIntent.host_id == host_id,
                        SqlProjectSessionCleanupIntent.created_at < cutoff,
                        tuple_(
                            SqlProjectSessionCleanupIntent.project_id,
                            SqlProjectSessionCleanupIntent.session_id,
                        ).in_(expired_keys[:_PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE]),
                    )
                )
            if len(expired_keys) > _PROJECT_CLEANUP_INTENT_DELETE_BATCH_SIZE:
                return None
            intent = session.execute(
                select(SqlProjectSessionCleanupIntent)
                .where(
                    SqlProjectSessionCleanupIntent.workspace_id == workspace_id,
                    SqlProjectSessionCleanupIntent.host_id == host_id,
                    SqlProjectSessionCleanupIntent.available_at <= claimed_at,
                )
                .order_by(
                    SqlProjectSessionCleanupIntent.available_at,
                    SqlProjectSessionCleanupIntent.project_id,
                    SqlProjectSessionCleanupIntent.session_id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if intent is None:
                return None
            token = secrets.token_hex(16)
            intent.lease_token = token
            intent.available_at = claimed_at + _PROJECT_CLEANUP_INTENT_LEASE_SECONDS
            return ProjectSessionCleanupIntent(
                project_id=intent.project_id,
                host_id=intent.host_id,
                session_id=intent.session_id,
                owner_user_id=intent.owner_user_id,
                created_at=intent.created_at,
                lease_token=token,
            )

        return run_write_transaction(
            self._session_immediate, "claim_project_session_cleanup_intent", write
        )

    def release_session_cleanup_intent(
        self,
        intent: ProjectSessionCleanupIntent,
        *,
        retry_after_seconds: int = 30,
    ) -> None:
        """Release a failed pass for retry after a short bounded delay."""
        if not self.session_cleanup_intent_tables_ready():
            return
        now = now_epoch()

        def write(session: Session) -> None:
            session.execute(
                update(SqlProjectSessionCleanupIntent)
                .where(
                    SqlProjectSessionCleanupIntent.workspace_id == current_workspace_id(),
                    SqlProjectSessionCleanupIntent.project_id == intent.project_id,
                    SqlProjectSessionCleanupIntent.host_id == intent.host_id,
                    SqlProjectSessionCleanupIntent.session_id == intent.session_id,
                    SqlProjectSessionCleanupIntent.lease_token == intent.lease_token,
                )
                .values(lease_token=None, available_at=now + retry_after_seconds)
            )

        run_write_transaction(
            self._session_immediate, "release_project_session_cleanup_intent", write
        )

    def complete_session_cleanup_intent(self, intent: ProjectSessionCleanupIntent) -> None:
        """Delete only the lease this worker claimed."""
        if not self.session_cleanup_intent_tables_ready():
            return

        def write(session: Session) -> None:
            session.execute(
                delete(SqlProjectSessionCleanupIntent).where(
                    SqlProjectSessionCleanupIntent.workspace_id == current_workspace_id(),
                    SqlProjectSessionCleanupIntent.project_id == intent.project_id,
                    SqlProjectSessionCleanupIntent.host_id == intent.host_id,
                    SqlProjectSessionCleanupIntent.session_id == intent.session_id,
                    SqlProjectSessionCleanupIntent.lease_token == intent.lease_token,
                )
            )

        run_write_transaction(
            self._session_immediate, "complete_project_session_cleanup_intent", write
        )

    def clear_session_cleanup_generation(
        self, host_id: str, generation: str, *, workspace_id: int
    ) -> bool:
        """Clear one wake generation only after every host intent has been removed."""
        if not self.session_cleanup_intent_tables_ready():
            return False

        def write(session: Session) -> bool:
            host = session.get(SqlHost, (workspace_id, host_id), with_for_update=True)
            if host is None or host.project_session_cleanup_generation != generation:
                return False
            remaining = session.scalar(
                select(literal(1))
                .select_from(SqlProjectSessionCleanupIntent)
                .where(
                    SqlProjectSessionCleanupIntent.workspace_id == workspace_id,
                    SqlProjectSessionCleanupIntent.host_id == host_id,
                )
                .limit(1)
            )
            if remaining is not None:
                return False
            result = session.execute(
                update(SqlHost)
                .where(
                    SqlHost.workspace_id == workspace_id,
                    SqlHost.host_id == host_id,
                    SqlHost.project_session_cleanup_generation == generation,
                )
                .values(project_session_cleanup_generation=None)
            )
            return cast(CursorResult[tuple[object]], result).rowcount == 1

        return run_write_transaction(
            self._session_immediate, "clear_project_session_cleanup_generation", write
        )

    def get_order(self, *, user_id: str | None) -> builtins.list[str] | None:
        """Return the active order used by project-list endpoints."""
        preference = self.get_order_preference(user_id=user_id)
        return preference["ordered_project_ids"] if preference["sort_mode"] == "manual" else None

    def get_order_preference(self, *, user_id: str | None) -> ProjectOrderPreference:
        """Read project ordering from the user's preferences."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_project_order") as session:
            # Decode raw bytes here so malformed values cannot fail in the ORM result processor.
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == _PROJECT_ORDER_KEY,
                )
            )
            return _decode_order(raw)

    def save_order(
        self, ids: builtins.list[str] | None, *, user_id: str | None
    ) -> ProjectOrderPreference:
        """Validate project ownership and update only the user's preference."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> ProjectOrderPreference:
            require_active_account(session, user_id)
            workspace_id = current_workspace_id()
            if ids is None:
                raw = session.scalar(
                    select(type_coerce(SqlPreference.value, LargeBinary))
                    .where(
                        SqlPreference.workspace_id == workspace_id,
                        SqlPreference.user_id == preference_user_id,
                        SqlPreference.key == _PROJECT_ORDER_KEY,
                    )
                    .with_for_update()
                )
                preference = _decode_order(raw)
                preference["sort_mode"] = "alphabetical"
                if raw is None:
                    return preference
                session.execute(
                    update(SqlPreference)
                    .where(
                        SqlPreference.workspace_id == workspace_id,
                        SqlPreference.user_id == preference_user_id,
                        SqlPreference.key == _PROJECT_ORDER_KEY,
                    )
                    .values(value=_encode_order(preference))
                )
                return preference
            if len(set(ids)) != len(ids) or any(
                re.fullmatch("[0-9a-f]{32}", project_id) is None for project_id in ids
            ):
                raise OmnigentError("Invalid project order", code=ErrorCode.INVALID_INPUT)
            # Primary-key reads of only the submitted ids, not the owner's whole set.
            owned_count = 0
            for start in range(0, len(ids), _ID_BATCH_SIZE):
                owned_count += len(
                    session.scalars(
                        select(SqlProject.id).where(
                            SqlProject.workspace_id == workspace_id,
                            SqlProject.id.in_(ids[start : start + _ID_BATCH_SIZE]),
                            SqlProject.user_id == user_id,
                        )
                    ).all()
                )
            if owned_count != len(ids):
                raise OmnigentError("Invalid project order", code=ErrorCode.INVALID_INPUT)
            preference: ProjectOrderPreference = {
                "sort_mode": "manual",
                "ordered_project_ids": ids,
            }
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=_PROJECT_ORDER_KEY,
                value=_encode_order(preference),
            )
            return preference

        return run_write_transaction(self._session_immediate, "save_project_order", write)


def _runtime_config_state(config: dict[str, Any]) -> tuple[bool, Any, Any, Any]:
    """Factory enabled state and the fields that choose its runtime target."""
    settings = config.get(FACTORY_CONFIG_KEY)
    return (
        isinstance(settings, dict) and settings.get("enabled") is True,
        config.get("host_type"),
        config.get("host_id"),
        config.get("workspace"),
    )
