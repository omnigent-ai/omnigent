"""Database utilities — engine caching, session management, helpers."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import random
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict, TypeVar

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError, DisconnectionError, NoSuchModuleError

if TYPE_CHECKING:
    from alembic.config import Config
    from sqlalchemy.engine.interfaces import DBAPICursor, ExceptionContext, ExecutionContext
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from omnigent.db.cockroachdb import (
    _crdb_server_version,
    _initialize_or_verify_crdb_schema,
    _prepare_crdb_schema_transaction,
    _verify_crdb_read_committed,
)
from omnigent.db.metrics import record_transaction_retry
from omnigent.db.query_context import query_name_scope
from omnigent.entities import NewConversationItem

_logger = logging.getLogger(__name__)

# A callable that returns a context manager yielding a Session.
ManagedSessionMaker = Callable[[], AbstractContextManager[Session]]


class NamedManagedSessionMaker(Protocol):
    """Managed session factory carrying its engine and semantic namespace."""

    engine: Engine
    query_name_prefix: str

    def __call__(self, query_name: str) -> AbstractContextManager[Session]: ...


# A zero-argument callable returning a fresh database password (e.g. a
# short-lived Lakebase OAuth token). Invoked once per *new* DBAPI connection.
LakebaseTokenProvider = Callable[[], str]
_T = TypeVar("_T")


# ── Lakebase token-aware connections ───────────────────
#
# Databricks Lakebase (managed Postgres) authenticates with a short-lived
# OAuth token (~1h TTL, rotated) used as the Postgres *password* — there is no
# static password to bake into the URL. To stay connected we must mint a fresh
# token for every new physical connection instead of pinning one at engine
# construction. This is OPT-IN: it activates only when a token provider is
# resolvable (``OMNIGENT_LAKEBASE_INSTANCE`` is set, or a provider was injected
# via :func:`set_lakebase_token_provider`). When it is not active, engine
# creation is byte-for-byte the legacy static-URI path (SQLite or
# static-password Postgres) — see :func:`_create_engine`.

# Env var naming the Lakebase database *instance* whose OAuth token should be
# minted per connection. Its presence is what flips a Postgres engine into
# token-refresh mode.
_LAKEBASE_INSTANCE_ENV = "OMNIGENT_LAKEBASE_INSTANCE"

# Recycle (close + reopen) pooled connections older than this many seconds.
# Static deployments use 30 min (stale-connection hygiene). Lakebase lowers it
# to 10 min so a connection is rebuilt — and its OAuth token re-minted via the
# ``do_connect`` hook — comfortably before the ~1h token lifetime lapses, even
# for connections that sit idle in the pool across a rotation.
_SERVER_POOL_RECYCLE_SECONDS = 1800
_LAKEBASE_POOL_RECYCLE_SECONDS = 600

# Process-wide override, primarily for tests and for callers that want to plug
# in their own token source (e.g. a non-default Databricks auth flow) without
# the env-var path. ``None`` means "not overridden".
_lakebase_token_provider_override: LakebaseTokenProvider | None = None


def set_lakebase_token_provider(provider: LakebaseTokenProvider | None) -> None:
    """
    Install (or clear) a process-wide Lakebase token provider.

    When set, every Postgres engine subsequently created by
    :func:`get_or_create_engine` mints its connection password by calling
    *provider* once per new DBAPI connection, and uses the shorter
    Lakebase pool-recycle window. Pass ``None`` to clear the override and
    fall back to the ``OMNIGENT_LAKEBASE_INSTANCE`` env-var path.

    This is the documented seam for swapping the token source: the default
    env-var path mints tokens via the Databricks SDK
    (:func:`_databricks_lakebase_token_provider`), but a deployment with a
    bespoke credential flow can inject its own zero-arg ``() -> str`` here.

    :param provider: A zero-arg callable returning a fresh password string,
        or ``None`` to clear a previously installed override.
    """
    global _lakebase_token_provider_override
    _lakebase_token_provider_override = provider


def _databricks_lakebase_token_provider(instance_name: str) -> str:
    """
    Mint a fresh short-lived Lakebase OAuth token via the Databricks SDK.

    Uses ambient Databricks authentication (the workspace's app identity /
    service principal when running inside a Databricks App, or a configured
    profile / env credentials elsewhere). The returned token is used as the
    Postgres password for a single connection; it expires in roughly an hour,
    which is why it is re-minted per connection rather than cached.

    :param instance_name: The Lakebase database instance name, e.g.
        ``"omnigent-db"`` (the value of ``OMNIGENT_LAKEBASE_INSTANCE``).
    :returns: A short-lived OAuth token string to use as the DB password.
    :raises ImportError: If the ``databricks-sdk`` (the ``databricks`` extra)
        is not installed.
    """
    from databricks.sdk import WorkspaceClient

    workspace_client = WorkspaceClient()
    credential = workspace_client.database.generate_database_credential(
        request_id=str(uuid.uuid4()),
        instance_names=[instance_name],
    )
    if not credential.token:
        raise RuntimeError(
            f"Databricks returned no Lakebase credential token for instance "
            f"{instance_name!r}. Verify the instance name and that this identity "
            f"has access to it."
        )
    return credential.token


def _resolve_lakebase_token_provider() -> LakebaseTokenProvider | None:
    """
    Return the active Lakebase token provider, or ``None`` if not configured.

    Resolution order:

    1. A provider installed via :func:`set_lakebase_token_provider` (override).
    2. The Databricks SDK provider, bound to the instance named by
       ``OMNIGENT_LAKEBASE_INSTANCE``.
    3. ``None`` — no token path; engines use the static-URI behavior.

    :returns: A zero-arg ``() -> str`` token provider, or ``None``.
    """
    if _lakebase_token_provider_override is not None:
        return _lakebase_token_provider_override
    instance_name = os.environ.get(_LAKEBASE_INSTANCE_ENV)
    if instance_name:
        return lambda: _databricks_lakebase_token_provider(instance_name)
    return None


def _install_lakebase_token_refresh(
    engine: Engine,
    token_provider: LakebaseTokenProvider,
) -> Callable[[object, object, list[object], dict[str, object]], None]:
    """
    Wire *engine* to refresh its connection password on every new connection.

    Registers a SQLAlchemy ``do_connect`` listener that overwrites the
    ``password`` connection parameter with a freshly minted token immediately
    before each physical DBAPI connection is opened. ``do_connect`` fires once
    per *new* connection (not per pool checkout), so pooled connections reuse
    their token until recycled — which is why :func:`_create_engine` pairs this
    with the shorter ``_LAKEBASE_POOL_RECYCLE_SECONDS`` window.

    :param engine: The SQLAlchemy engine to attach the listener to.
    :param token_provider: Zero-arg callable returning a fresh password.
    :returns: The registered listener (returned so callers/tests can assert it
        is wired and exercise it directly).
    """

    def _provide_fresh_token(
        _dialect: object,
        _conn_rec: object,
        _cargs: list[object],
        cparams: dict[str, object],
    ) -> None:
        # do_connect lets us mutate the connection params psycopg receives.
        # Overwriting ``password`` here means the token is read fresh for each
        # new connection — never baked into the cached engine's URL.
        cparams["password"] = token_provider()

    event.listen(engine, "do_connect", _provide_fresh_token)
    return _provide_fresh_token


# ── URL normalization ──────────────────────────────────


def normalize_database_url(url: str) -> str:
    """Rewrite a PaaS ``postgres://`` / ``postgresql://`` URL to the
    ``postgresql+psycopg://`` form SQLAlchemy needs; other URLs pass through.

    :param url: A SQLAlchemy-compatible database URL.
    :returns: The URL with the psycopg3 dialect specifier applied when needed.
    """
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    if url.startswith("cockroachdb://"):
        return "cockroachdb+psycopg://" + url[len("cockroachdb://") :]
    return url


def is_cockroachdb(dialect_name: str) -> bool:
    """Return whether *dialect_name* is the CockroachDB dialect."""
    return dialect_name == "cockroachdb"


def is_postgresql_family(dialect_name: str) -> bool:
    """Return whether a dialect accepts PostgreSQL-family DML."""
    return dialect_name in {"postgresql", "cockroachdb"}


def env_int(name: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
    """Read an integer environment setting, treating blank as unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}.") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}, got {raw!r}.")
    if maximum is not None and value > maximum:
        raise RuntimeError(f"{name} must be at most {maximum}, got {raw!r}.")
    return value


def _env_float(name: str, default: float, *, minimum: float) -> float:
    """Read a floating-point environment setting, treating blank as unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number, got {raw!r}.") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}, got {raw!r}.")
    return value


# ── Engine caching ─────────────────────────────────────

_engine_cache: dict[str, Engine] = {}
_engine_lock = threading.Lock()


def _create_engine(db_uri: str, *, pool: dict[str, Any] | None = None) -> Engine:
    """
    Create a SQLAlchemy engine with connection pool configuration.

    SQLite engines enable WAL journal mode and a 20s
    ``busy_timeout`` on every connection (not just sessions
    created via :func:`make_managed_session_maker`). Without WAL,
    multi-process workloads — REPL + Omnigent server + runner subprocess
    all hitting the same ``chat.db`` — surface as spurious
    ``disk I/O error`` and ``database is locked`` failures because
    the default ``journal_mode=DELETE`` only permits one writer at
    a time and synchronous-write contention propagates immediately.
    WAL also lets readers proceed concurrently with a writer.

    Non-SQLite databases use connection pooling with
    ``pool_pre_ping`` to verify connections before use. When a Lakebase
    token provider is active (see :func:`_resolve_lakebase_token_provider`),
    the engine additionally re-mints its OAuth token per new connection and
    uses a shorter ``pool_recycle`` window; otherwise the static URI (and its
    baked-in password, if any) is used unchanged.

    :param schema_policy: Create or migrate by default; verify requires a prepared schema.
    :param db_uri: SQLAlchemy database connection string, e.g.
        ``"sqlite:///mydb.db"`` or
        ``"postgresql://<user>:<password>@host/dbname"``.
    :param pool: Pool settings that replace the defaults, e.g. ``{"pool_size": 2}``.
    :returns: A configured :class:`~sqlalchemy.engine.Engine`.
    """
    db_uri = normalize_database_url(db_uri)
    is_sqlite = db_uri.startswith("sqlite")
    is_crdb = db_uri.startswith("cockroachdb+")
    if is_sqlite:
        # ``check_same_thread=False`` lets SQLAlchemy's pool hand a
        # connection to whichever worker thread asks for it (FastAPI,
        # asyncio.to_thread). The library still serializes access via
        # the pool, so this isn't a footgun — it just removes the
        # legacy single-thread restriction.
        engine = create_engine(
            db_uri,
            connect_args={"check_same_thread": False, "timeout": 20.0},
            # Give SQLite a modest pool above SQLAlchemy's default
            # QueuePool(5, 10) = 15, which the /health sidebar poll exhausts
            # under load (surfacing as "QueuePool ... timeout" 500s).
            # Deliberately NOT sized to the 200-token AnyIO thread limiter
            # like the Postgres branch below: SQLite serializes at the file
            # level, so handing out ~200 connections just lets that many
            # worker threads thrash SQLite's page-cache mutex and burn CPU
            # instead of queuing cheaply on the pool. ~40 total clears the
            # exhaustion without inviting lock contention.
            **{"pool_size": 15, "max_overflow": 25, "pool_timeout": 10, **(pool or {})},
        )

        # Apply WAL + busy_timeout on every fresh DBAPI connection
        # so AsyncSession instances and any other consumer all
        # benefit — the per-session PRAGMA in
        # :func:`make_managed_session_maker` only fires for code
        # paths that go through that helper.
        import sqlite3

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_conn: sqlite3.Connection, _conn_record: object) -> None:
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=20000")  # 20s
                cur.execute("PRAGMA synchronous=NORMAL")  # WAL-safe + fast
                cur.execute("PRAGMA foreign_keys=ON")
            finally:
                cur.close()

        return engine
    # Lakebase (managed Postgres) authenticates with a short-lived OAuth token
    # re-minted per connection; everything else uses the static URI as-is. The
    # token path is OPT-IN — ``_resolve_lakebase_token_provider`` returns
    # ``None`` unless ``OMNIGENT_LAKEBASE_INSTANCE`` is set or a provider was
    # injected — so a static-password Postgres URI is byte-for-byte unchanged.
    token_provider = _resolve_lakebase_token_provider()
    pool_recycle = (
        _LAKEBASE_POOL_RECYCLE_SECONDS if token_provider else _SERVER_POOL_RECYCLE_SECONDS
    )
    ping_idle_seconds = _env_float("OMNIGENT_DB_PING_IDLE_SECONDS", 5.0, minimum=0.0)
    engine_kwargs: dict[str, Any] = {
        # Verify connections are alive before checking them out
        # from the pool. Prevents "server has gone away" errors
        # after idle periods.
        "pool_pre_ping": ping_idle_seconds == 0,
        # Recycle connections older than this window. Prevents stale
        # connections when the database server restarts or closes idle
        # connections; in Lakebase token mode the shorter window also keeps
        # each connection's OAuth token refreshed ahead of its ~1h expiry.
        "pool_recycle": pool_recycle,
        # The defaults align the base pool with the server's 200-token AnyIO
        # thread limiter. The environment overrides are global for every
        # non-SQLite backend. SQLAlchemy permits a zero-sized base pool and
        # max_overflow=-1 for unlimited overflow.
        "pool_size": env_int("OMNIGENT_DB_POOL_SIZE", 200, minimum=0),
        "max_overflow": env_int("OMNIGENT_DB_MAX_OVERFLOW", 20, minimum=-1),
        # Bound the wait when the pool is exhausted instead of
        # blocking indefinitely; surfaces real saturation as an
        # error rather than a hang.
        "pool_timeout": _env_float("OMNIGENT_DB_POOL_TIMEOUT", 10.0, minimum=0.0),
        **(pool or {}),
    }
    if is_crdb:
        engine_kwargs["isolation_level"] = "READ COMMITTED"
    try:
        engine = create_engine(db_uri, **engine_kwargs)
    except (ImportError, NoSuchModuleError) as exc:
        if is_crdb:
            raise RuntimeError(
                "CockroachDB support requires the optional dependencies. "
                "Install them with `pip install 'omnigent[cockroachdb]'`."
            ) from exc
        if isinstance(exc, ModuleNotFoundError):
            # SQLAlchemy imports the DBAPI lazily in create_engine; a missing
            # Postgres driver surfaces as an opaque "No module named 'psycopg'".
            # Bare re-raise on pass-through keeps the original truly untouched.
            translated = _translate_missing_driver_error(db_uri, exc)
            if translated is exc:
                raise
            raise translated from exc
        if isinstance(exc, NoSuchModuleError):
            # PaaS-style postgres:// is not a SQLAlchemy dialect at all; append
            # conversion guidance for direct --database-uri callers (the spawn
            # path normalizes it away). Non-Postgres dialect errors re-raise bare.
            scheme = db_uri.split("://", 1)[0].lower()
            if not scheme.startswith("postgres"):
                raise
            raise NoSuchModuleError(
                f"{exc}. The scheme '{scheme}://' is not a valid SQLAlchemy "
                f"dialect — use 'postgresql+psycopg://<rest of your URI>' "
                f"(and install the driver via the 'omnigent[postgres]' extra "
                f"if needed)."
            ) from exc
        raise
    if token_provider:
        _install_lakebase_token_refresh(engine, token_provider)
    if ping_idle_seconds > 0:
        _install_idle_ping(engine, ping_idle_seconds)
    return engine


_LAST_USED_KEY = "omnigent.last_used"


def _install_idle_ping(engine: Engine, idle_seconds: float) -> None:
    """Ping a pooled connection at checkout only after it sat idle for *idle_seconds*."""

    def _mark_used(_dbapi_connection: Any, record: Any, *_args: Any) -> None:
        record.info[_LAST_USED_KEY] = time.monotonic()

    def _ping_if_idle(dbapi_connection: Any, record: Any, _proxy: Any) -> None:
        last_used = record.info.get(_LAST_USED_KEY)
        if last_used is not None and time.monotonic() - last_used < idle_seconds:
            return
        try:
            engine.dialect.do_ping(dbapi_connection)
        except engine.dialect.loaded_dbapi.Error as exc:
            if engine.dialect.is_disconnect(exc, dbapi_connection, None):
                raise DisconnectionError() from exc
            raise
        record.info[_LAST_USED_KEY] = time.monotonic()

    event.listen(engine, "connect", _mark_used)
    event.listen(engine, "checkin", _mark_used)
    event.listen(engine, "checkout", _ping_if_idle)


def _translate_missing_driver_error(db_uri: str, exc: ModuleNotFoundError) -> ModuleNotFoundError:
    """
    Rewrite a missing-DBAPI-driver import error into an actionable one.

    When :func:`_create_engine` builds a Postgres engine but the ``psycopg``
    driver is not installed, SQLAlchemy raises a bare
    ``ModuleNotFoundError: No module named 'psycopg'`` from inside
    ``create_engine``. That is technically correct but gives the operator no
    hint that the driver ships in an optional extra. This returns a
    replacement error whose message names the exact install commands.

    Only the dialect part of *db_uri* is echoed (never the credentials), so
    the message is safe to log.

    :param db_uri: The connection string being opened, e.g.
        ``"postgresql+psycopg://user:pass@host/db"``.
    :param exc: The original ``ModuleNotFoundError`` from ``create_engine``.
    :returns: A new ``ModuleNotFoundError`` with an actionable message when the
        backend is Postgres and the driver is the missing module; otherwise the
        original *exc* unchanged.
    """
    # Echo only the dialect — never the credentials. Prefer SQLAlchemy's own
    # URL parser over string surgery; fall back to a plain scheme split for
    # strings make_url rejects (the message must never crash error handling).
    try:
        backend = make_url(db_uri).drivername
    except Exception:  # noqa: BLE001 — any parse failure falls back
        backend = db_uri.split("://", 1)[0]
    if "postgres" not in backend.lower() or exc.name not in {"psycopg", "psycopg2"}:
        return exc
    install_commands = (
        "    uv tool install omnigent --with 'psycopg[binary]'   "
        "# uv tool (e.g. `omni`/`omnigent` CLI)\n"
        "    pip install 'omnigent[postgres]'                    "
        "# the extra that bundles the driver\n"
        "    pip install 'psycopg[binary]'                       "
        "# plain virtualenv\n"
    )
    if exc.name == "psycopg2":
        # Installing psycopg 3 would NOT fix the psycopg2 dialects — the
        # guidance must lead with switching the URI scheme.
        message = (
            f"Database backend '{backend}' selects the legacy PostgreSQL "
            f"driver 'psycopg2', which is not installed. Preferred fix: "
            f"change the URI scheme to 'postgresql+psycopg://' (the modern "
            f"psycopg 3 dialect) and install the driver with one of:\n"
            f"{install_commands}"
            f"Alternatively, keep the psycopg2 dialect by installing it "
            f"explicitly: pip install psycopg2-binary\n"
            f"The Postgres backend is selected via OMNIGENT_DATABASE_URI / "
            f"--database-uri."
        )
    else:
        message = (
            f"Database backend '{backend}' needs the PostgreSQL driver "
            f"'{exc.name}', which is not installed. Install it with one of:\n"
            f"{install_commands}"
            f"The Postgres backend is selected via OMNIGENT_DATABASE_URI / "
            f"--database-uri."
        )
    return ModuleNotFoundError(message, name=exc.name)


SchemaPolicy = Literal["create", "verify"]


class SchemaOptions(TypedDict, total=False):
    """Explicit initialization policy for concrete store builders."""

    schema_policy: SchemaPolicy


def schema_options(schema_policy: SchemaPolicy) -> SchemaOptions:
    """Forward only the verify policy."""
    return {"schema_policy": "verify"} if schema_policy == "verify" else {}


def get_or_create_engine(db_uri: str, *, schema_policy: SchemaPolicy = "create") -> Engine:
    """
    Return a cached engine for the given URI, creating one if needed.

    On first creation, initializes or upgrades the database schema
    by running migrations to head. See
    :func:`_initialize_or_verify_schema`.

    :param db_uri: SQLAlchemy database connection string, e.g.
        ``"sqlite:///mydb.db"`` or
        ``"postgresql://<user>:<password>@host/dbname"``.
    :returns: A :class:`~sqlalchemy.engine.Engine` for the given URI.
    :raises RuntimeError: If automatic schema migration fails.
    """
    db_uri = normalize_database_url(db_uri)
    if db_uri not in _engine_cache:
        with _engine_lock:
            if db_uri not in _engine_cache:
                engine = _create_engine(db_uri)
                _initialize_or_verify_schema(engine, db_uri, **schema_options(schema_policy))
                from omnigent.runtime.telemetry import instrument_sqlalchemy_engine

                instrument_sqlalchemy_engine(engine)
                _engine_cache[db_uri] = engine
                return engine
    if schema_policy == "verify":
        _initialize_or_verify_schema(_engine_cache[db_uri], db_uri, schema_policy="verify")
    return _engine_cache[db_uri]


def create_small_pool_engine(db_uri: str, *, pool_size: int, pool_timeout: float) -> Engine:
    """Return a new, uncached engine with a small pool of its own, so its load can't
    starve the shared engine's pool. The schema is migrated through the shared engine.
    Each call opens another pool, so create it once per process and dispose it on shutdown.

    :param pool_size: Connections in the pool; there is no overflow.
    :param pool_timeout: Seconds a checkout waits for a free connection.
    """
    get_or_create_engine(db_uri)
    engine = _create_engine(
        db_uri, pool={"pool_size": pool_size, "max_overflow": 0, "pool_timeout": pool_timeout}
    )
    from omnigent.runtime.telemetry import instrument_sqlalchemy_engine

    instrument_sqlalchemy_engine(engine)
    return engine


def get_or_create_conversation_engine(
    conv_uri: str, *, schema_policy: SchemaPolicy = "create"
) -> Engine:
    """
    Return a cached engine for the Agent Platform DB URI.

    Unlike :func:`get_or_create_engine`, this does NOT run Alembic
    migrations — the AP DB is expected to be a fresh database that
    gets its tables created via ``ConversationBase.metadata.create_all()``.
    For the common case where AP DB == Omnigent DB, callers should
    use :func:`get_or_create_engine` directly and share the engine.

    :param schema_policy: Create tables by default, or verify without schema writes.
    :param conv_uri: SQLAlchemy database URI for the AP DB.
    :returns: A :class:`~sqlalchemy.engine.Engine` for the given URI.
    """
    conv_uri = normalize_database_url(conv_uri)
    if conv_uri not in _engine_cache:
        with _engine_lock:
            if conv_uri not in _engine_cache:
                engine = _create_engine(conv_uri)
                _ensure_conversation_tables(engine, **schema_options(schema_policy))
                from omnigent.runtime.telemetry import instrument_sqlalchemy_engine

                instrument_sqlalchemy_engine(engine)
                _engine_cache[conv_uri] = engine
                return engine
    if schema_policy == "verify":
        _ensure_conversation_tables(_engine_cache[conv_uri], schema_policy="verify")
    return _engine_cache[conv_uri]


def _ensure_conversation_tables(engine: Engine, *, schema_policy: SchemaPolicy = "create") -> None:
    """Prepare conversation tables, or verify an existing schema without writes."""
    if schema_policy == "verify":
        if is_cockroachdb(engine.dialect.name):
            _verify_crdb_read_committed(engine, _crdb_server_version(engine))
        _verify_conversation_schema(engine)
        return  # Another server owns schema setup for this conversation database.

    from omnigent.db.db_models import ConversationBase

    with query_name_scope("omnigent.database.ensure_conversation_schema"):
        if is_cockroachdb(engine.dialect.name):
            version = _crdb_server_version(engine)
            _verify_crdb_read_committed(engine, version)
            with engine.connect() as connection:
                _prepare_crdb_schema_transaction(connection, version)
                ConversationBase.metadata.create_all(bind=connection, checkfirst=True)
                connection.commit()
        else:
            ConversationBase.metadata.create_all(bind=engine, checkfirst=True)
        ensure_fts_table(engine)


def _set_alembic_database_url(config: Config, db_uri: str) -> None:
    """Store a database URL safely in Alembic's ConfigParser-backed config."""
    config.set_main_option("sqlalchemy.url", db_uri.replace("%", "%%"))


def _build_alembic_config(db_uri: str) -> Config:
    """
    Build an Alembic ``Config`` pointed at our migrations directory.

    Centralized so :func:`_run_migrations` and the
    :func:`omnigent debug db-upgrade` CLI command share the same
    config (URL, script location). The script_location in
    ``alembic.ini`` is relative — resolve it against the ini
    file's parent so the config works from any working directory.

    :param db_uri: SQLAlchemy database URL, e.g.
        ``"sqlite:///mydb.db"`` or ``"postgresql://..."``.
    :returns: A populated ``alembic.config.Config`` ready to hand
        to ``alembic.command.upgrade``.
    """
    from alembic.config import Config

    alembic_ini = Path(__file__).parent / "alembic.ini"
    config = Config(str(alembic_ini))
    _set_alembic_database_url(config, db_uri)
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    return config


def _run_migrations(engine: Engine, db_uri: str) -> None:
    """
    Bring the database schema up to head.

    Always invokes ``alembic.command.upgrade("head")`` regardless
    of whether application tables already exist. Alembic is
    idempotent — when the database is already at head this is a
    fast no-op (one ``SELECT`` on ``alembic_version``) — so the
    extra call is cheap, and it's the only way for column-level
    follow-up migrations (e.g. an ``ALTER TABLE ... ADD COLUMN``)
    to land on databases that were initialized at an earlier
    revision. The previous ``if expected_tables.issubset(...): return``
    short-circuit silently skipped those migrations, leaving
    existing DBs missing columns that the runtime expects.

    :param engine: The SQLAlchemy engine bound to the target
        database.
    :param db_uri: Database connection string forwarded to
        Alembic's ``sqlalchemy.url`` config option, e.g.
        ``"sqlite:///mydb.db"``.
    :raises RuntimeError: If the database revision is newer than
        the revisions known to this build.
    """
    from alembic import command

    from omnigent.db.db_models import ConversationBase, OmnigentBase

    current = _get_current_db_revision(engine)
    head = _get_head_db_revision(db_uri)
    _verify_db_revision_is_supported(db_uri, current, head)

    _logger.info("Running database migrations...")
    config = _build_alembic_config(db_uri)
    # Pass a shared connection so Alembic operates within the same engine.
    # Most dialects let Alembic own transaction demarcation. CRDB needs an
    # externally started SERIALIZABLE transaction for schema changes; on
    # versions that provide it, autocommit_before_ddl is also enabled.
    with query_name_scope("omnigent.database.run_migrations"):
        crdb_version = (
            _crdb_server_version(engine) if is_cockroachdb(engine.dialect.name) else None
        )
        with engine.connect() as connection:
            if crdb_version is not None:
                _prepare_crdb_schema_transaction(connection, crdb_version)
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            if crdb_version is not None:
                if connection.in_transaction():
                    connection.commit()
                _prepare_crdb_schema_transaction(connection, crdb_version)
                for base in (OmnigentBase, ConversationBase):
                    base.metadata.create_all(bind=connection, checkfirst=True)
                connection.commit()
            else:
                # If a future migration is added but a caller forgets to wire
                # it into the chain, create_all still creates missing tables.
                for base in (OmnigentBase, ConversationBase):
                    base.metadata.create_all(bind=engine, checkfirst=True)


def run_migrations_with_retry(
    db_uri: str,
    *,
    schema_policy: SchemaPolicy = "create",
    max_attempts: int = 8,
    backoff_seconds: float = 3.0,
    engine_factory: Callable[[str], Engine] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Connect and run migrations, retrying a cold database with backoff.

    Managed Postgres endpoints (e.g. Databricks Lakebase) suspend after
    an idle window and take several seconds to resume. A process that
    boots and migrates once at startup can hit that resume window and
    fail with a transient :class:`~sqlalchemy.exc.OperationalError`
    ("the database system is starting up" / connection refused). Callers
    that treat a startup exception as fatal then crash-loop until the DB
    happens to be warm. Retrying the connect+migrate with linear backoff
    lets a cold start self-heal.

    A fresh engine is created per attempt and disposed afterward so a
    poisoned connection pool from a failed attempt is never reused. Only
    :class:`~sqlalchemy.exc.OperationalError` is retried; every other
    exception (including a real migration/schema error) propagates
    immediately. The final attempt's error is re-raised so a genuinely
    unreachable database still fails loudly.

    :param db_uri: SQLAlchemy database URL to connect and migrate.
    :param max_attempts: Total connect+migrate attempts before giving
        up. Must be >= 1.
    :param backoff_seconds: Base linear backoff; attempt *n* sleeps
        ``backoff_seconds * n`` before attempt *n+1*.
    :param engine_factory: Callable returning an :class:`Engine` for the
        URI. Defaults to :func:`sqlalchemy.create_engine`. Injectable
        for tests.
    :param sleep: Sleep function, injectable for tests. Defaults to
        :func:`time.sleep`.
    :raises sqlalchemy.exc.OperationalError: If every attempt fails to
        connect.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if engine_factory is None:
        import sqlalchemy

        engine_factory = sqlalchemy.create_engine

    from sqlalchemy.exc import OperationalError

    for attempt in range(1, max_attempts + 1):
        engine = engine_factory(db_uri)
        try:
            if schema_policy == "verify":
                _initialize_or_verify_schema(engine, db_uri, **schema_options(schema_policy))
            else:
                _run_migrations(engine, db_uri)
            return
        except OperationalError as exc:
            if attempt == max_attempts:
                _logger.error(
                    "Database not reachable after %d attempt(s); giving up",
                    max_attempts,
                )
                raise
            delay = backoff_seconds * attempt
            _logger.warning(
                "DB connect/migrate attempt %d/%d failed (%s); retrying in %.0fs "
                "(a managed endpoint may be resuming from suspend)",
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            sleep(delay)
        finally:
            engine.dispose()


def _get_current_db_revision(engine: Engine) -> str | tuple[str, ...] | None:
    """
    Return the database's current Alembic revision or branch revisions.

    ``None`` means the database has no ``alembic_version`` table at
    all — i.e. nothing has ever been migrated against this database.
    A single revision returns its string. An interrupted merge can leave
    multiple branch heads; return those together so startup can verify every
    revision before attempting recovery.

    :param engine: SQLAlchemy engine bound to the target database.
    :returns: The current revision hash (e.g. ``"c9d3a1f2e4b5"``) or
        a tuple of branch heads, or ``None`` when no revision is recorded.
    """
    from alembic.runtime.migration import MigrationContext

    with query_name_scope("omnigent.database.select_current_revision"):
        inspector = inspect(engine)
        if "alembic_version" not in inspector.get_table_names():
            return None
        with engine.connect() as connection:
            ctx = MigrationContext.configure(connection)
            heads = tuple(sorted(ctx.get_current_heads()))
            if not heads:
                return None
            return heads[0] if len(heads) == 1 else heads


_migration_heads: dict[tuple[str, tuple[str, ...], bool, bool], str] = {}
_migration_heads_lock = threading.Lock()


def _get_head_db_revision(db_uri: str) -> str:
    """
    Return the head Alembic revision for our migrations directory.

    Reads the migration scripts on disk (not the database). Raises
    if the migrations directory is empty or otherwise has no head —
    that would indicate a packaging bug.

    :param db_uri: Database URL — only used to build an Alembic
        ``Config`` pointing at our scripts directory; the database
        itself is not contacted.
    :returns: The head revision hash, e.g. ``"c9d3a1f2e4b5"``.
    :raises RuntimeError: If no head revision is defined.
    """
    from alembic import util
    from alembic.script import ScriptDirectory

    config = _build_alembic_config(db_uri)
    script = ScriptDirectory.from_config(config)
    location = Path(script.dir).resolve()
    version_locations = tuple(
        str(Path(util.coerce_resource_to_filename(path)).resolve())
        for path in (script.version_locations or (str(location / "versions"),))
    )
    key = (
        str(location),
        version_locations,
        script.sourceless,
        getattr(script, "recursive_version_locations", False),
    )
    # Building the revision map reloads every migration module, which costs
    # time and, under coverage, memory.
    with _migration_heads_lock:
        if key not in _migration_heads:
            head = script.get_current_head()
            if head is None:
                raise RuntimeError(
                    "No Alembic head revision found — "
                    "the migrations directory appears to be empty."
                )
            _migration_heads[key] = head
        return _migration_heads[key]


def _verify_db_revision_is_supported(
    db_uri: str,
    current: str | tuple[str, ...] | None,
    head: str,
) -> None:
    """Reject a database revision that is unknown to this build."""
    if current is None or current == head:
        return

    from alembic.script import ScriptDirectory
    from alembic.util import CommandError

    script = ScriptDirectory.from_config(_build_alembic_config(db_uri))
    try:
        for revision in (current,) if isinstance(current, str) else current:
            script.get_revision(revision)
    except CommandError as exc:
        raise RuntimeError(
            "Omnigent database schema is newer than this version of Omnigent "
            f"(found revision {current!r}, latest supported revision {head!r}). "
            "Upgrade Omnigent before using this database."
        ) from exc


def _initialize_or_verify_schema(
    engine: Engine, db_uri: str, *, schema_policy: SchemaPolicy = "create"
) -> None:
    """
    Bring a fresh or stale database to head before the server starts.

    Four cases:

    - **Fresh DB** (no ``alembic_version`` table) — run migrations to
      head. This covers brand-new SQLite files and freshly created
      Postgres schemas.
    - **At head** — no-op.
    - **Behind head** — log a warning, attempt an automatic Alembic
      upgrade to head, then verify that the database reached head.
      If the migration fails, re-raise with context so the server
      still terminates with an actionable error instead of continuing
      against an incompatible schema.
    - **Newer than this build** — stop without attempting a migration
      and tell the operator to upgrade Omnigent.

    :param engine: SQLAlchemy engine bound to the target database.
    :param db_uri: Database URL, used both for Alembic config and in
        any migration-failure error message.
    :raises RuntimeError: If automatic schema migration fails or does
        not bring the database to head.
    """
    if schema_policy == "verify":
        if is_cockroachdb(engine.dialect.name):
            _verify_crdb_read_committed(engine, _crdb_server_version(engine))
        current = _get_current_db_revision(engine)
        head = _get_head_db_revision(db_uri)
        _verify_db_revision_is_supported(db_uri, current, head)
        if current != head:
            raise RuntimeError(
                "This server requires a ready database prepared by an all server; "
                "run `omnigent server` once with the default plane "
                f"(found revision {current!r}, expected {head!r})"
            )
        return

    if is_cockroachdb(engine.dialect.name):
        _initialize_or_verify_crdb_schema(engine, db_uri)
        return

    head = _get_head_db_revision(db_uri)
    current = _get_current_db_revision(engine)
    _verify_db_revision_is_supported(db_uri, current, head)

    if current is None:
        _run_migrations(engine, db_uri)
        return

    if current != head:
        _logger.warning(
            "Omnigent database schema is out of date "
            "(found revision %r, expected %r); attempting automatic migration.",
            current,
            head,
        )
        try:
            _run_migrations(engine, db_uri)
        except Exception as exc:
            raise RuntimeError(
                f"Omnigent database schema is out of date "
                f"(found revision {current!r}, expected {head!r}) "
                f"and automatic migration failed. Take a backup of your database, then run\n"
                f"\n"
                f"    omnigent debug db-upgrade {db_uri!r}\n"
                f"\n"
                f"to inspect or retry the migration manually."
            ) from exc

        migrated = _get_current_db_revision(engine)
        if migrated != head:
            raise RuntimeError(
                f"Omnigent automatic database migration did not reach head "
                f"(started at {current!r}, now at {migrated!r}, expected {head!r}). "
                f"Take a backup of your database, then run\n"
                f"\n"
                f"    omnigent debug db-upgrade {db_uri!r}\n"
                f"\n"
                f"to inspect or retry the migration manually."
            )


def clear_engine_cache() -> None:
    """
    Dispose of all cached engines and clear the engine cache.

    Intended for test teardown to ensure a fresh database state
    between test runs.
    """
    with _engine_lock:
        for engine in _engine_cache.values():
            engine.dispose()
        _engine_cache.clear()


# ── Managed session ────────────────────────────────────
#
# A managed session runs on a Connection it checks out itself, so a read-only
# session ends with one ROLLBACK: closing that Connection while its
# transaction is still active rolls it back and tells the pool the
# transaction was already reset. Sessions that may have written COMMIT; the
# pool then still issues its usual rollback-on-return. Pools that hand every
# checkout the same DBAPI connection (StaticPool, SingletonThreadPool) keep the
# always-COMMIT behaviour: a nested session there shares the outer
# transaction, so rolling it back would discard the outer session's writes.

# Connection-record ``info`` key, reset at every transaction begin.
_TRANSACTION_WROTE_KEY = "omnigent.transaction_wrote"
# Execution option for per-session setup statements (SQLite PRAGMAs) whose
# effect does not depend on the transaction committing.
_SESSION_SETUP_OPTION = "omnigent_session_setup"

_READ_ONLY_LEADING_KEYWORDS = frozenset({"select", "with", "show", "explain", "describe", "desc"})
_LEADING_SQL_NOISE = re.compile(r"(?:\s+|--[^\n]*|/\*.*?\*/|\()*", re.DOTALL)
_LEADING_SQL_KEYWORD = re.compile(r"[a-z]+", re.IGNORECASE)
# Words that make a read-shaped statement write, lock, or have side effects
# that only a COMMIT publishes: data-modifying CTEs, SELECT ... INTO,
# SELECT ... FOR UPDATE, EXPLAIN ANALYZE, sequence and notify functions.
_WRITE_SQL_KEYWORDS = re.compile(
    r"\b(?:insert|update|delete|merge|upsert|replace|into|create|alter|drop|truncate"
    r"|grant|revoke|lock|call|copy|notify|pg_notify|nextval|setval|analy[sz]e)\b",
    re.IGNORECASE,
)

# Longer statements (expanded IN lists, multi-row inserts) are classified
# without caching so the cache cannot retain large SQL strings.
_MAX_CACHED_STATEMENT_LENGTH = 2048

_write_tracking_lock = threading.Lock()


def _is_read_only_statement(statement: str) -> bool:
    if len(statement) > _MAX_CACHED_STATEMENT_LENGTH:
        return _classify_read_only_statement(statement)
    return _cached_read_only_statement(statement)


def _classify_read_only_statement(statement: str) -> bool:
    """Return whether ``statement`` is certainly read-only.

    Deliberately conservative: anything not recognised as a plain read counts
    as a write, so the worst misclassification costs one extra COMMIT.
    Functions with transactional side effects called from a plain SELECT
    (e.g. Postgres ``set_config(..., true)``) are not detected.
    """
    noise = _LEADING_SQL_NOISE.match(statement)
    body = statement[noise.end() :] if noise else statement
    keyword = _LEADING_SQL_KEYWORD.match(body)
    if keyword is None or keyword.group().lower() not in _READ_ONLY_LEADING_KEYWORDS:
        return False
    return _WRITE_SQL_KEYWORDS.search(body) is None


_cached_read_only_statement = functools.lru_cache(maxsize=4096)(_classify_read_only_statement)


def _reset_transaction_wrote(connection: Connection) -> None:
    connection.info[_TRANSACTION_WROTE_KEY] = False


def _record_transaction_write(
    connection: Connection,
    _cursor: DBAPICursor,
    statement: str,
    _parameters: object,
    context: ExecutionContext | None,
    _executemany: bool,
) -> None:
    info = connection.info
    if info.get(_TRANSACTION_WROTE_KEY):
        return
    if context is not None:
        if context.execution_options.get(_SESSION_SETUP_OPTION):
            return
        # ``isdelete``/``isddl`` live on the default execution context only.
        if (
            context.isinsert
            or context.isupdate
            or getattr(context, "isdelete", False)
            or getattr(context, "isddl", False)
        ):
            info[_TRANSACTION_WROTE_KEY] = True
            return
    if not _is_read_only_statement(statement):
        info[_TRANSACTION_WROTE_KEY] = True


_TRANSACTIONAL_READ_SQL = re.compile(
    r"advisory|set_config|\bfor\s+(?:no\s+key\s+)?(?:update|share|key\s+share)\b",
    re.IGNORECASE,
)
_AUTOCOMMIT_READ_KEY = "omnigent.autocommit_read"


def _runs_outside_transaction(
    connection: Connection, statement: str, context: ExecutionContext | None
) -> bool:
    if context is None or getattr(context, "_is_server_side", False):
        return False
    if context.execution_options.get("isolation_level") is not None:
        return False
    if connection.dialect.default_isolation_level != "READ COMMITTED":
        return False
    return _is_read_only_statement(statement) and not _TRANSACTIONAL_READ_SQL.search(statement)


def _autocommit_leading_reads(
    connection: Connection,
    cursor: DBAPICursor,
    statement: str,
    _parameters: object,
    context: ExecutionContext | None,
    _executemany: bool,
) -> None:
    dbapi_connection = cursor.connection  # type: ignore[attr-defined]
    if dbapi_connection.info.transaction_status != 0:
        return
    if _runs_outside_transaction(connection, statement, context):
        dbapi_connection.autocommit = True
        connection.info[_AUTOCOMMIT_READ_KEY] = True


def _restore_transactional_mode(connection: Connection) -> None:
    if connection.info.pop(_AUTOCOMMIT_READ_KEY, False):
        dbapi_connection = connection.connection.dbapi_connection
        if dbapi_connection is not None and not dbapi_connection.closed:
            dbapi_connection.autocommit = False


def _restore_after_execute(
    connection: Connection,
    _cursor: DBAPICursor,
    _statement: str,
    _parameters: object,
    _context: ExecutionContext | None,
    _executemany: bool,
) -> None:
    _restore_transactional_mode(connection)


def _restore_after_error(context: ExceptionContext) -> None:
    if context.connection is None:
        return
    try:
        _restore_transactional_mode(context.connection)
    except Exception:
        _logger.debug("could not restore transactional mode after an error", exc_info=True)


def _disable_auto_prepare(dbapi_connection: Any, _record: Any, _proxy: Any) -> None:
    dbapi_connection.prepare_threshold = None


def _install_write_tracking(engine: Engine) -> None:
    """Track per transaction whether any executed statement may have written."""
    with _write_tracking_lock:
        if event.contains(engine, "before_cursor_execute", _record_transaction_write):
            return
        event.listen(engine, "begin", _reset_transaction_wrote)
        event.listen(engine, "before_cursor_execute", _record_transaction_write)
        if engine.dialect.name == "postgresql" and engine.dialect.driver == "psycopg":
            event.listen(engine, "before_cursor_execute", _autocommit_leading_reads)
            event.listen(engine, "after_cursor_execute", _restore_after_execute)
            event.listen(engine, "handle_error", _restore_after_error)
            event.listen(engine, "checkout", _disable_auto_prepare)


class _ConnectionBoundSession(Session):
    """Session confined to the managed Connection it was created with.

    Another bind would check out a second connection whose writes the
    managed session neither tracks nor commits.
    """

    def get_bind(self, mapper: Any = None, *, bind: Any = None, **kwargs: Any) -> Any:
        if bind is not None and bind is not self.bind:
            raise ValueError(
                "managed sessions are bound to a single connection; "
                "use a session from the other engine's maker instead"
            )
        return super().get_bind(mapper, bind=bind, **kwargs)


def _session_may_have_written(session: Session, connection: Connection) -> bool:
    """Whether committing ``session``'s open transaction could persist anything.

    Call after ``session.flush()``. Unknown state counts as a write. Two
    cases look like reads and are rolled back rather than committed: writes
    through a raw DBAPI cursor (``session.connection().connection.cursor()``),
    which should go through ``session.execute`` instead, and SELECTs with
    transactional side effects, which need an explicit ``session.commit()``.
    """
    if session.new or session.dirty or session.deleted:
        return True
    if connection.invalidated:
        return True
    if not connection.in_transaction():
        return False
    return bool(connection.info.get(_TRANSACTION_WROTE_KEY, True))


def _end_session_transaction(session: Session) -> None:
    """Commit ``session`` if it may have written; otherwise leave it for close.

    A read-only transaction stays open so :func:`_close_managed_session` ends
    it with the single ROLLBACK issued by closing its Connection. Sessions on
    a shared-connection pool (bound to the Engine) always COMMIT.
    """
    connection = session.bind
    if not isinstance(connection, Connection):
        session.commit()
        return
    session.flush()
    if _session_may_have_written(session, connection):
        session.commit()


def _close_managed_session(session: Session) -> None:
    """Close the Connection first, then the Session; never leak the checkout."""
    try:
        connection = session.bind
        if isinstance(connection, Connection):
            _close_managed_connection(connection)
    finally:
        session.close()


def _close_managed_connection(connection: Connection) -> None:
    try:
        if connection.get_transaction() is not None and not connection.in_transaction():
            # A failed COMMIT leaves an inactive transaction behind; closing over
            # it would skip the pool's rollback-on-return with work still open.
            connection.rollback()
        connection.close()
    except BaseException:
        # A failed ROLLBACK leaves the connection checked out; invalidating
        # returns its pool slot and discards the possibly-open transaction.
        if not connection.invalidated:
            try:
                connection.invalidate()
            except Exception:
                _logger.warning("could not invalidate a managed connection", exc_info=True)
        raise


def _configure_sqlite_session(session: Session) -> None:
    setup = {_SESSION_SETUP_OPTION: True}
    session.execute(text("PRAGMA foreign_keys = ON"), execution_options=setup)
    session.execute(text("PRAGMA busy_timeout = 20000"), execution_options=setup)  # 20s


# Ambient per-engine sessions for a read-only "share one checkout" scope. When
# active (see :func:`shared_read_scope`), ``managed_session()`` reuses the
# scope's session for its engine instead of opening a fresh pool checkout,
# collapsing several back-to-back reads (e.g. the access-control check's
# permission + conversation lookups) into a single connection round-trip.
# Keyed by ``id(engine)`` so distinct engines (split-DB) still get independent
# checkouts. Unset outside a scope, so it is a strict no-op for every ordinary
# caller.
_shared_read_sessions: ContextVar[dict[int, Session] | None] = ContextVar(
    "omnigent_shared_read_sessions", default=None
)


@contextmanager
def shared_read_scope() -> Iterator[None]:
    """Collapse back-to-back reads into one pool checkout per engine.

    Within this scope, ``managed_session()`` reuses a single session per
    engine rather than checking out a fresh pooled connection (plus a
    ``pool_pre_ping`` round-trip) on every store call. Intended for a short,
    strictly READ-ONLY burst — an access-control check, a snapshot assembly —
    where the per-call checkout dominates the actual query time.

    Nesting reuses the outer scope. Write makers (``immediate=True``) never
    participate, so they keep their own ``BEGIN IMMEDIATE`` isolation even
    when nested here. Never hold this open across network I/O: it pins a
    pooled connection for the scope's whole duration. On exit, sessions end
    as in :func:`make_managed_session_maker`.
    """
    if _shared_read_sessions.get() is not None:
        # Already inside a scope — the outer one owns the sessions.
        yield
        return
    sessions: dict[int, Session] = {}
    token = _shared_read_sessions.set(sessions)
    try:
        yield
        for session in sessions.values():
            _end_session_transaction(session)
    finally:
        try:
            # Closing each Connection rolls back whatever is still open.
            # ExitStack runs every close even if an earlier one raises.
            with ExitStack() as cleanup:
                for session in sessions.values():
                    cleanup.callback(_close_managed_session, session)
        finally:
            _shared_read_sessions.reset(token)


def rollback_shared_reads() -> None:
    """Roll back the enclosing :func:`shared_read_scope` after a caught read failure.

    A failed statement leaves a Postgres transaction aborted, so every later
    read on the shared session fails until it is rolled back. Call this from
    the ``except`` block that swallows a read error inside the scope; the next
    read starts a fresh transaction. No-op outside a scope.
    """
    for session in (_shared_read_sessions.get() or {}).values():
        session.rollback()


def release_shared_read_session(engine: Engine) -> None:
    """End and return *engine*'s checkout from an enclosing :func:`shared_read_scope`.

    Multi-page reads that open independent short-lived transactions
    (``reuse_shared_reads=False``) call this before paging so they never hold a
    second pooled connection concurrently with the ambient scope's checkout
    (which would deadlock on ``pool_size=1, max_overflow=0``). Subsequent reads
    in the same scope lazily open a fresh shared session. No-op outside a scope.
    """
    shared = _shared_read_sessions.get()
    if shared is None:
        return
    session = shared.pop(id(engine), None)
    if session is None:
        return
    try:
        _end_session_transaction(session)
    finally:
        _close_managed_session(session)


def make_managed_session_maker(
    engine: Engine,
    *,
    immediate: bool = False,
    reuse_shared_reads: bool = True,
) -> ManagedSessionMaker:
    """
    Create a context-manager factory for database sessions.

    Each session checks out its own Connection. Sessions that may have
    written (any executed statement not recognised as a plain read, or
    pending ORM changes) COMMIT, followed by SQLAlchemy's default
    rollback-on-return. Read-only and failed sessions end with a single
    ROLLBACK: closing the Connection while its transaction is active rolls it
    back and the pool skips its own reset. Raw DBAPI cursor writes and
    SELECTs with transactional side effects count as reads and are rolled
    back. The session is confined to that Connection: passing another bind
    raises. Engines whose pool shares one DBAPI connection (StaticPool,
    SingletonThreadPool) keep sessions bound to the Engine and always COMMIT,
    so a nested session cannot roll back an outer session's writes.
    When the underlying dialect is SQLite, each session additionally
    enables ``PRAGMA foreign_keys`` and sets a 20-second
    ``busy_timeout``.

    :param engine: The SQLAlchemy engine to bind sessions to.
    :param immediate: When ``True`` and the dialect is SQLite, starts
        the transaction with ``BEGIN IMMEDIATE`` to acquire the write
        lock before any read, preventing check-then-insert races.
        No-op on PostgreSQL (``SELECT ... FOR UPDATE`` is used there).
    :param reuse_shared_reads: False when each read batch must end its own
        transaction even inside a shared read scope.
    :returns: A callable that, when invoked, returns a context
        manager yielding a :class:`~sqlalchemy.orm.Session`.
    """
    # expire_on_commit=False keeps column attributes accessible on ORM
    # instances after the session commits and closes. Without it, SQLAlchemy
    # expires all attributes on commit, and any access outside the session
    # context (e.g. after the ``with session:`` block exits) raises
    # DetachedInstanceError. This is safe here because each managed session
    # is short-lived and single-writer, so there is no cross-session stale
    # data concern.
    is_sqlite = engine.dialect.name == "sqlite"
    if isinstance(engine.pool, (StaticPool, SingletonThreadPool)):
        engine_factory = sessionmaker(bind=engine, expire_on_commit=False)

        def open_session() -> Session:
            return engine_factory()

    else:
        _install_write_tracking(engine)
        connection_factory = sessionmaker(class_=_ConnectionBoundSession, expire_on_commit=False)

        def open_session() -> Session:
            connection = engine.connect()
            try:
                return connection_factory(bind=connection)
            except BaseException:
                connection.close()
                raise

    @contextmanager
    def managed_session() -> Iterator[Session]:
        """
        Yield a managed :class:`~sqlalchemy.orm.Session`.

        Commits on clean exit when it may have written, otherwise rolls back.
        For SQLite backends, enables foreign key enforcement and sets a
        busy timeout before yielding.

        Inside a :func:`shared_read_scope` (and only for read makers), the
        scope's per-engine session is reused instead of a fresh checkout;
        the scope — not this block — owns its commit/close.
        """
        if not immediate and reuse_shared_reads:
            shared = _shared_read_sessions.get()
            if shared is not None:
                key = id(engine)
                session = shared.get(key)
                if session is None:
                    session = open_session()
                    # Register before the PRAGMAs so that, if one raises, the
                    # scope still closes the checked-out connection.
                    shared[key] = session
                    if is_sqlite:
                        _configure_sqlite_session(session)
                yield session
                return
        session = open_session()
        try:
            if is_sqlite:
                # PRAGMAs must run before BEGIN IMMEDIATE: foreign_keys is
                # a no-op inside a transaction, and busy_timeout must be
                # set before lock acquisition or it doesn't apply.
                _configure_sqlite_session(session)
                if immediate:
                    # Acquire write lock before any read to prevent
                    # concurrent check-then-insert races on SQLite. Counts
                    # as a write, so these sessions always COMMIT.
                    session.execute(text("BEGIN IMMEDIATE"))
            yield session
            _end_session_transaction(session)
        finally:
            _close_managed_session(session)

    return managed_session


def make_named_managed_session_maker(
    engine: Engine,
    *,
    query_name_prefix: str,
    immediate: bool = False,
    reuse_shared_reads: bool = True,
) -> NamedManagedSessionMaker:
    """Create managed sessions whose database work always has a semantic name.

    The supplied suffix is joined to ``query_name_prefix`` and remains active
    through the session's implicit flush and commit. A nested
    :func:`query_name_scope` can provide a more specific name for one statement.

    :param engine: The SQLAlchemy engine to bind sessions to.
    :param query_name_prefix: Stable namespace shared by the store's queries,
        e.g. ``"omnigent.file_store"``.
    :param immediate: Forwarded to :func:`make_managed_session_maker`.
    :param reuse_shared_reads: Forwarded to :func:`make_managed_session_maker`.
    :returns: A callable accepting one semantic query-name suffix per session.
    """
    prefix = query_name_prefix.rstrip(".")
    if not prefix.strip():
        raise ValueError("query_name_prefix must not be empty")

    managed_session = make_managed_session_maker(
        engine, immediate=immediate, reuse_shared_reads=reuse_shared_reads
    )

    class _NamedManagedSessionMaker:
        """Bind transaction naming metadata to the managed session callable."""

        def __init__(self) -> None:
            self.engine = engine
            self.query_name_prefix = prefix

        @contextmanager
        def __call__(self, query_name: str) -> Iterator[Session]:
            if not query_name.strip():
                raise ValueError("query_name must not be empty")
            with query_name_scope(f"{prefix}.{query_name}"), managed_session() as session:
                yield session

    return _NamedManagedSessionMaker()


def _is_serialization_failure(exc: DBAPIError) -> bool:
    """Return whether a DBAPI error carries SQLSTATE 40001."""
    original = exc.orig
    return (
        getattr(original, "sqlstate", None) == "40001"
        or getattr(original, "pgcode", None) == "40001"
    )


def run_write_transaction(
    session_maker: NamedManagedSessionMaker,
    operation_name: str,
    callback: Callable[[Session], _T],
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    random_value: Callable[[], float] = random.random,
) -> _T:
    """Replay CRDB serialization failures and MySQL deadlock victims.

    The callback must contain database work only. Callers must perform cache
    invalidation and external side effects after this function returns. The
    supplied maker remains responsible for query naming, commit, rollback,
    SQLite write isolation, and session cleanup on every attempt.
    """
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    dialect = session_maker.engine.dialect.name
    qualified_name = f"{session_maker.query_name_prefix}.{operation_name}"

    for attempt in range(max_retries + 1):
        try:
            with session_maker(operation_name) as session:
                return callback(session)
        except DBAPIError as exc:
            retryable = (is_cockroachdb(dialect) and _is_serialization_failure(exc)) or (
                dialect == "mysql" and getattr(exc.orig, "args", ())[:1] == (1213,)
            )
            if not retryable:
                raise
            if attempt == max_retries:
                record_transaction_retry(qualified_name, "exhausted")
                _logger.error(
                    "Database transaction retries exhausted",
                    extra={"db_operation": qualified_name, "retry_count": attempt},
                )
                raise
            ceiling = min(0.025 * (2**attempt), 0.1)
            delay = ceiling * random_value()
            record_transaction_retry(qualified_name, "scheduled")
            _logger.warning(
                "Retrying database transaction after a concurrency conflict",
                extra={
                    "db_operation": qualified_name,
                    "retry_count": attempt + 1,
                    "retry_delay_seconds": delay,
                },
            )
            sleep(delay)
    raise AssertionError("transaction retry loop exited unexpectedly")


# ── ID generation ──────────────────────────────────────

# Recognised conversation-item types, validated at id generation. The item's
# type lives in the ``conversation_items.type`` column, not in its id. Kept in
# parity with ``ITEM_TYPE_TO_DATA_CLS`` (see the db util tests).
_ITEM_TYPES: frozenset[str] = frozenset(
    {
        "message",
        "function_call",
        "function_call_output",
        "error",
        "reasoning",
        "compaction",
        "native_tool",
        "resource_event",
        "slash_command",
        "terminal_command",
        "routing_decision",
    }
)


def generate_agent_id() -> str:
    """
    Generate a unique agent identifier.

    :returns: A bare 32-char hex uuid,
        e.g. ``"0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c"``.
    """
    return uuid.uuid4().hex


def builtin_agent_id(name: str) -> str:
    """
    Deterministic agent id for a built-in agent, derived from its name.

    Same shape and length as :func:`generate_agent_id` (bare 32-char hex), but
    stable across processes: a multi-tenant deployment reseeds the built-ins into
    an ephemeral per-pod store, where a random id would change each boot and
    dangle a persisted ``conversation.agent_id``. Do NOT revert built-in seeding
    to :func:`generate_agent_id` (guarded by the ``builtin_agent_id`` tests).

    :param name: The built-in agent's unique name, e.g. ``"polly"``.
    :returns: A deterministic bare 32-char hex id.
    """
    digest = hashlib.sha256(f"builtin:{name}".encode()).hexdigest()
    return digest[:32]


def installed_agent_id(owner: str | None, name: str) -> str:
    """
    Deterministic id for an installed user agent, derived from owner and name.

    Makes "one install per owner and name" a primary-key invariant, so two
    concurrent installs of the same agent collide instead of both inserting.

    :param owner: Installing user, or ``None`` on an auth-less server.
    :param name: The agent's name, e.g. ``"orion"``.
    :returns: A deterministic bare 32-char hex id.
    """
    digest = hashlib.sha256(f"installed:{owner or ''}\0{name}".encode()).hexdigest()
    return digest[:32]


def uploaded_agent_id(owner: str | None, name: str, content_digest: str, attempt: int = 0) -> str:
    """
    Deterministic id for an uploaded agent, derived from owner, name, and bundle content.

    The same owner uploading the same files under the same name (each
    ``omnigent run --harness codex``, say) gets the same id, so the session binds
    the row the first upload created instead of adding one per run.

    :param owner: Uploading user, or ``None`` on an auth-less server.
    :param name: The agent's name, e.g. ``"codex"``.
    :param content_digest: :func:`omnigent.server.bundles.bundle_content_digest`
        of the upload.
    :param attempt: ``0`` first; the next attempt when the row at an earlier id
        was edited since (an MCP edit) and so no longer holds this content.
    :returns: A deterministic bare 32-char hex id.
    """
    key = f"uploaded:{owner or ''}\0{name}\0{content_digest}\0{attempt}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def generate_file_id() -> str:
    """
    Generate a unique file identifier.

    :returns: A bare 32-char hex uuid,
        e.g. ``"a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"``.
    """
    return uuid.uuid4().hex


def generate_conversation_id() -> str:
    """
    Generate a unique conversation identifier.

    :returns: A bare 32-char hex uuid,
        e.g. ``"e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9"``.
    """
    return uuid.uuid4().hex


def generate_task_id() -> str:
    """
    Generate a unique task (response) identifier.

    :returns: A string of the form ``"resp_<32-char hex>"``,
        e.g. ``"resp_d8e9f0a1b2c3d4e5f6a7b8c9d0e1f2a3"``.
    """
    return f"resp_{uuid.uuid4().hex}"


def generate_item_id(item_type: str) -> str:
    """
    Generate a unique conversation-item identifier.

    *item_type* is validated against :data:`_ITEM_TYPES` but no longer encoded
    into the id — the type lives in the ``conversation_items.type`` column.

    :param item_type: One of the members of :data:`_ITEM_TYPES`.
    :returns: A bare 32-char hex uuid, e.g. ``"a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"``.
    :raises ValueError: If *item_type* is not a recognised type.
    """
    if item_type not in _ITEM_TYPES:
        raise ValueError(f"unknown item type: {item_type!r}")
    return uuid.uuid4().hex


# ── FTS (SQLite FTS5) ─────────────────────────────────

_FTS_TABLE = "conversation_items_fts"

_CREATE_FTS = text(
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {_FTS_TABLE} USING fts5("
    "item_id UNINDEXED, conversation_id UNINDEXED, search_text)"
)

# Dialects that support SQLite's FTS5 extension. Cloudflare D1 is SQLite
# served over HTTP, so it gets full-text search too — gate FTS on the dialect
# *family*, not the literal name "sqlite". (The engine-level WAL/PRAGMA path in
# ``_create_engine`` stays sqlite-only: those are local-file concerns that D1
# neither needs nor supports over the wire.)
_FTS5_DIALECTS = frozenset({"sqlite", "cloudflare_d1"})


def _supports_fts5(dialect_name: str) -> bool:
    """
    Whether *dialect_name* is a SQLite-family dialect that supports FTS5.

    :param dialect_name: A SQLAlchemy ``dialect.name``, e.g. ``"sqlite"``,
        ``"cloudflare_d1"``, or ``"postgresql"``.
    :returns: ``True`` for SQLite and SQLite-over-the-wire dialects (D1),
        ``False`` otherwise.
    """
    return dialect_name in _FTS5_DIALECTS


def _verify_conversation_schema(engine: Engine) -> None:
    """Refuse an unprepared conversation database without creating any tables."""
    from omnigent.db.db_models import ConversationBase

    required = set(ConversationBase.metadata.tables)
    if _supports_fts5(engine.dialect.name):
        required.add(_FTS_TABLE)
    missing = required - set(inspect(engine).get_table_names())
    if missing:
        raise RuntimeError(
            "This server requires a ready conversation database prepared by an all server; "
            "run `omnigent server` once with the default plane "
            f"(missing tables: {', '.join(sorted(missing))})"
        )


def ensure_fts_table(engine: Engine, *, schema_policy: SchemaPolicy = "create") -> None:
    """
    Create the FTS5 virtual table on SQLite-family dialects. Idempotent.

    The verify policy only inspects the existing conversation schema. The
    default creates FTS5 where supported; without FTS5 it does nothing.

    :param engine: The SQLAlchemy engine whose dialect is inspected.
        On a SQLite-family dialect (SQLite or Cloudflare D1) the
        ``conversation_items_fts`` virtual table is created if absent.
    """
    # Store construction calls this independently of the ordinary schema setup.
    if schema_policy == "verify":
        _verify_conversation_schema(engine)
        return

    if _supports_fts5(engine.dialect.name):
        with query_name_scope("omnigent.database.ensure_fts_table"), engine.connect() as conn:
            conn.execute(_CREATE_FTS)
            conn.commit()


def insert_fts(
    session: Session,
    item_id: str,
    conversation_id: str,
    search_text: str,
) -> None:
    """
    Dual-write a row into the FTS5 table (SQLite-family dialects only).

    On dialects without FTS5 this is a no-op.

    :param session: An active SQLAlchemy session. Its bound engine's
        dialect is checked to decide whether to write.
    :param item_id: The conversation-item ID to index, e.g.
        ``"msg_a1b2c3d4..."``.
    :param conversation_id: The parent conversation ID, e.g.
        ``"conv_e4f5a6b7..."``.
    :param search_text: Plain-text content to store in the FTS
        index for this item.
    """
    if session.bind and _supports_fts5(session.bind.dialect.name):
        session.execute(
            text(
                f"INSERT INTO {_FTS_TABLE}"
                "(item_id, conversation_id, search_text) "
                "VALUES (:item_id, :cid, :st)"
            ),
            {"item_id": item_id, "cid": conversation_id, "st": search_text},
        )


def insert_fts_bulk(
    session: Session,
    rows: list[tuple[str, str, str]],
) -> None:
    """
    Dual-write multiple rows into the FTS5 table in a single INSERT.

    On dialects without FTS5 this is a no-op. An empty ``rows`` list is also
    a no-op.

    :param session: An active SQLAlchemy session.
    :param rows: Each tuple is ``(item_id, conversation_id, search_text)``.
    """
    if not rows:
        return
    if not (session.bind and _supports_fts5(session.bind.dialect.name)):
        return
    # 3 params per row; keep total < 999 (SQLite's safe SQLITE_MAX_VARIABLE_NUMBER
    # on pre-3.32 builds). Newer SQLite raised the limit to 32766, but chunking at
    # 300 is safe on all versions.
    _CHUNK_SIZE = 300
    for chunk_start in range(0, len(rows), _CHUNK_SIZE):
        chunk = rows[chunk_start : chunk_start + _CHUNK_SIZE]
        placeholders = ", ".join(f"(:item_id_{i}, :cid_{i}, :st_{i})" for i in range(len(chunk)))
        params: dict[str, str] = {}
        for i, (item_id, conversation_id, search_text) in enumerate(chunk):
            params[f"item_id_{i}"] = item_id
            params[f"cid_{i}"] = conversation_id
            params[f"st_{i}"] = search_text
        session.execute(
            text(
                f"INSERT INTO {_FTS_TABLE}"
                f"(item_id, conversation_id, search_text) "
                f"VALUES {placeholders}"
            ),
            params,
        )


def delete_fts_by_conversation(session: Session, conversation_id: str) -> None:
    """
    Remove all FTS rows for a conversation (SQLite-family dialects only).

    On dialects without FTS5 this is a no-op.

    :param session: An active SQLAlchemy session. Its bound engine's
        dialect is checked to decide whether to delete.
    :param conversation_id: The conversation whose FTS rows should be
        removed, e.g. ``"conv_e4f5a6b7..."``.
    """
    if session.bind and _supports_fts5(session.bind.dialect.name):
        session.execute(
            text(f"DELETE FROM {_FTS_TABLE} WHERE conversation_id = :cid"),
            {"cid": conversation_id},
        )


def delete_fts_by_conversation_ids(session: Session, conv_ids: list[str]) -> None:
    """
    Remove all FTS rows for a list of conversations in a single query.

    No-op when ``conv_ids`` is empty or the dialect lacks FTS5.

    :param session: An active SQLAlchemy session.
    :param conv_ids: Conversation IDs whose FTS rows should be removed.
    """
    if not conv_ids:
        return
    if session.bind and _supports_fts5(session.bind.dialect.name):
        placeholders = ", ".join(f":cid{i}" for i in range(len(conv_ids)))
        params = {f"cid{i}": cid for i, cid in enumerate(conv_ids)}
        session.execute(
            text(f"DELETE FROM {_FTS_TABLE} WHERE conversation_id IN ({placeholders})"),
            params,
        )


# ── Search text extraction ─────────────────────────────


def extract_search_text(item: NewConversationItem) -> str:
    """
    Extract plain text for FTS from an item's data, per DBSPEC.

    The item has already been Pydantic-validated, so required fields
    (content, name, arguments, output, summary) are guaranteed
    present. We use direct dict access to fail loud if that
    assumption is ever violated.

    Content/summary blocks are heterogeneous (text, image, etc.)
    so we filter to only text-bearing blocks via ``.get("text")``.

    :param item: A Pydantic-validated conversation item whose
        ``type`` is one of ``"message"``, ``"function_call"``,
        ``"function_call_output"``, ``"reasoning"``,
        ``"compaction"``, ``"native_tool"``, ``"resource_event"``,
        ``"slash_command"``, ``"terminal_command"``, or
        ``"routing_decision"``.
    :returns: A single plain-text string suitable for FTS indexing.
    :raises ValueError: If *item.type* is not a recognised type.
    """
    from omnigent.entities.conversation import CompactionData

    data = item.data.model_dump()
    if item.type == "message":
        return " ".join(
            block["text"]
            for block in data["content"]
            if isinstance(block, dict) and block.get("text")
        )
    if item.type == "function_call":
        return f"{data['name']} {data['arguments']}"
    if item.type == "function_call_output":
        return str(data["output"])
    if item.type == "error":
        return " ".join(part for part in (data["source"], data["code"], data["message"]) if part)
    if item.type == "reasoning":
        return " ".join(
            block["text"]
            for block in data["summary"]
            if isinstance(block, dict) and block.get("text")
        )
    if item.type == "compaction":
        assert isinstance(item.data, CompactionData)
        return item.data.summary
    if item.type == "native_tool":
        # Native tool items are opaque provider dicts — no
        # meaningful text to index for search.
        return ""
    if item.type == "resource_event":
        # Resource lifecycle records are metadata. Index only the stable
        # identifiers so persistence succeeds and basic resource lookup can
        # find the event, without dumping opaque metadata into FTS.
        return " ".join(
            part
            for part in (data["event_type"], data["resource_id"], data["resource_type"])
            if part
        )
    if item.type == "slash_command":
        # Index command name + args + stdout so FTS can find a
        # historical Skill invocation by what the operator typed
        # or what the command echoed. ``output`` may be absent
        # (skills with no inline stdout); coerce to "" for join.
        return " ".join(
            part for part in (data["name"], data["arguments"], data.get("output") or "") if part
        )
    if item.type == "terminal_command":
        # Index the command input + stdout so FTS can find historical
        # !cmd executions by what was typed or what was printed.
        return " ".join(
            part for part in (data.get("input") or "", data.get("stdout") or "") if part
        )
    if item.type == "routing_decision":
        # Index model + rationale so FTS can find a router verdict by
        # the model it picked or its one-line explanation.
        return " ".join(part for part in (data.get("model"), data.get("rationale")) if part)
    raise ValueError(f"unknown item type: {item.type!r}")


def strip_nul_bytes(value: str) -> str:
    """
    Remove NUL (``0x00``) bytes from a string bound for a text column.

    PostgreSQL ``text``/``varchar`` columns reject NUL bytes outright
    (``psycopg.DataError: PostgreSQL text fields cannot contain NUL
    (0x00) bytes``), so any tool output, message, or search text that
    embeds a NUL — e.g. a tool that returns the contents of a binary
    file — would otherwise abort the whole ``INSERT``. SQLite tolerates
    NUL, so stripping uniformly here also keeps the two backends
    behaving identically. NUL carries no textual or full-text-search
    meaning, so removing it is lossless for our purposes.

    :param value: The string about to be persisted to a text column,
        e.g. a JSON-serialized item payload or an FTS search string.
    :returns: The same string with every ``"\\x00"`` removed; returned
        unchanged when no NUL bytes are present.
    """
    return value.replace("\x00", "")


def build_search_snippet(
    text: str,
    query: str,
    *,
    context: int = 60,
    max_len: int = 160,
) -> str | None:
    """
    Build a short excerpt of ``text`` centered on the first ``query`` match.

    Powers the session-search preview: the sidebar/palette matches on chat
    content, so a hit is often invisible in the session title. This returns
    the matching span plus a little surrounding context, with ``…`` marking
    elided ends, so the UI can show *where* a session matched.

    Matching is case-insensitive substring (mirrors the ``LIKE`` filter that
    selected the row). Whitespace in ``text`` is collapsed first so a match
    inside a multi-line tool output renders as one clean line.

    :param text: The item's plain search text to excerpt from.
    :param query: The user's search string, e.g. ``"deploy error"``.
    :param context: Characters of context to keep on each side of the match.
    :param max_len: Hard cap on the returned snippet length (excluding the
        ``…`` markers) so a giant match term can't blow up the row.
    :returns: The excerpt, or ``None`` when ``query`` is empty or does not
        occur in ``text`` (caller then falls back to no preview).
    """
    if not query:
        return None
    collapsed = " ".join(text.split())
    idx = collapsed.lower().find(query.lower())
    if idx == -1:
        return None
    match_end = idx + len(query)
    start = max(0, idx - context)
    end = min(len(collapsed), match_end + context)
    # Keep the total under max_len, but never clamp the matched term itself out
    # of the window — otherwise the UI would highlight nothing. A pathologically
    # long match term overflows max_len rather than being cut mid-term.
    if end - start > max_len:
        end = max(start + max_len, match_end)
    snippet = collapsed[start:end]
    if start > 0:
        snippet = f"…{snippet}"
    if end < len(collapsed):
        snippet = f"{snippet}…"
    return snippet


# ── Timestamp ──────────────────────────────────────────


def now_epoch() -> int:
    """
    Return the current time as Unix epoch seconds (integer).

    :returns: Seconds since 1970-01-01 00:00:00 UTC, truncated to
        an integer.
    """
    return int(time.time())


def now_epoch_us() -> int:
    """
    Return the current time as Unix epoch microseconds (integer).

    Used for change-detection timestamps (``comments.updated_at``)
    where consecutive writes inside the same second must still produce
    distinct, ordered values — second-granularity ``now_epoch`` would
    make back-to-back mutations indistinguishable to diff-based
    consumers like the ``WS /v1/sessions/updates`` fingerprint.
    Microseconds rather than nanoseconds because epoch-µs stays below
    JavaScript's ``Number.MAX_SAFE_INTEGER`` (until ~2255), so web
    clients read the JSON value exactly.

    :returns: Microseconds since 1970-01-01 00:00:00 UTC.
    """
    return time.time_ns() // 1_000


def utc_day(epoch_seconds: int) -> str:
    """
    Return the UTC calendar day for a Unix epoch timestamp.

    The day key used to bucket per-user daily cost: a session spanning
    midnight UTC splits its spend across both days. Always UTC so the
    bucket is unambiguous across deployments.

    :param epoch_seconds: Unix epoch seconds, e.g. ``1749081600``.
    :returns: The UTC date as ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
    """
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).date().isoformat()
