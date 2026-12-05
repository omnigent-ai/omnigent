"""SQLAlchemy table definitions for the omnigent database."""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.mysql import BINARY as MySQLBinary
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar
from sqlalchemy.dialects.postgresql import VARCHAR as PGVarchar
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.compression import CompressedText
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, EnvelopedJSON, EnvelopedText
from omnigent.entities.comment import COMMENT_ANCHOR_MAX_STORED_BYTES
from omnigent.entities.project import (
    MANDATE_PROPOSALS_MAX_STORED_BYTES,
    PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES,
    PROJECT_IDENTITY_SCOPE_MAX_BYTES,
    PROJECT_MANDATE_MAX_BYTES,
    PROJECT_MANDATE_MAX_STORED_BYTES,
)
from omnigent.util.uuid import InvalidUuidError as InvalidUuidError
from omnigent.util.uuid import normalize_uuid as normalize_uuid
from omnigent.util.uuid import uuid_to_bytes as uuid_to_bytes

if TYPE_CHECKING:
    from sqlalchemy import Connection, Dialect, Table
    from sqlalchemy.sql.compiler import DDLCompiler
    from sqlalchemy.sql.ddl import BaseDDLElement
    from sqlalchemy.sql.schema import SchemaItem

# 32-byte sha256 digest column. LargeBinary → BYTEA (Postgres) / BLOB (SQLite),
# but MySQL cannot index a BLOB without a key-prefix length, so use fixed-length
# BINARY(32) there — an exact fit for the digest and fully indexable.
_CKSUM32 = LargeBinary(32).with_variant(MySQLBinary(32), "mysql")

# MySQL stores these documents as BLOB (at most 65,535 bytes), so writes that
# compress past that fail before reaching MySQL. Other dialects keep the uncapped codec.
_MYSQL_BLOB_TEXT = CompressedText().with_variant(CompressedText(max_stored_bytes=65_535), "mysql")


class Uuid16(TypeDecorator[str]):
    """A uuid stored as 16 raw bytes, presented to Python as bare 32-char hex.

    Our ids are opaque 128-bit uuid4s stored as raw bytes — ``BYTEA``
    (PostgreSQL), ``BLOB`` (SQLite / D1), fixed-length ``BINARY(16)`` (MySQL,
    where a BLOB is not indexable without a key-prefix length). The rest of
    the system keeps the readable bare 32-char hex form (entities, JSON
    blobs, URLs, the FTS mirror), so this type converts at the column
    boundary and nothing else has to change. Binds accept bare, dashed, or
    legacy-prefixed uuids; results always come back as bare lowercase hex.
    Result values guard the same driver variance ``CompressedText`` does:
    ``bytes``, ``memoryview`` (some drivers), or ``str`` (already hex).

    Malformed binds raise ``InvalidUuidError``, wrapped by SQLAlchemy in
    ``StatementError``. The server maps these invalid URL ids to a 404.
    """

    impl = LargeBinary(16)
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "mysql":
            return dialect.type_descriptor(MySQLBinary(16))
        return dialect.type_descriptor(LargeBinary(16))

    def process_bind_param(self, value: str | uuid.UUID | None, dialect: object) -> bytes | None:
        del dialect
        if value is None:
            return None
        return uuid_to_bytes(value)

    def process_result_value(
        self, value: bytes | memoryview | str | None, dialect: object
    ) -> str | None:
        del dialect
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return bytes(value).hex()


class OmnigentBase(DeclarativeBase):
    """Declarative base for the Omnigent operational tables.

    Covers agents, files, users, tokens, session permissions,
    conversation metadata, comments, policies, hosts, and daily costs.
    Grouped under their own ``metadata`` so schema creation and Alembic
    autogenerate can target the Omnigent side independently of the
    conversation tables.
    """


class ConversationBase(DeclarativeBase):
    """Declarative base for the conversation tables.

    Covers ``conversations``, ``conversation_items``, and
    ``conversation_labels`` — the user-facing conversation surface
    (the Agent-Platform-side tables). Kept under their own ``metadata``
    so they can be created and, when ``conversation_storage_location``
    is configured, hosted on a separate physical database from the
    Omnigent tables.
    """


# Default workspace id stamped on every row and used as the leading
# member of every composite primary key. 0 is the single-workspace /
# unassigned sentinel: with no workspace bound to the request, all rows
# live in workspace 0.
DEFAULT_WORKSPACE_ID = 0

# Ambient per-request workspace id. Stores are process-wide singletons, so
# the active workspace can't ride on the store instance — it lives here.
# OSS leaves this at the default (single-workspace 0); a multi-tenant
# deployment (e.g. universe) sets it per request from the authenticated
# context (via ``workspace_scope`` in middleware). Reads and inserts
# resolve it through ``current_workspace_id()`` so the same store code
# scopes to the caller's workspace without threading the id through every
# signature — keeping this file byte-identical across deployments.
_current_workspace_id: ContextVar[int] = ContextVar(
    "omnigent_workspace_id", default=DEFAULT_WORKSPACE_ID
)


def current_workspace_id() -> int:
    """Return the workspace id bound to the active request/context.

    Defaults to :data:`DEFAULT_WORKSPACE_ID` (0) — the single-workspace OSS
    deployment. Multi-tenant deployments set it per request so every
    primary-key lookup, filter, and insert scopes to that workspace.
    """
    return _current_workspace_id.get()


@contextlib.contextmanager
def workspace_scope(workspace_id: int) -> Iterator[None]:
    """Bind *workspace_id* for the duration of the ``with`` block.

    Used by multi-tenant request middleware (and tests) to scope all
    store access to one workspace; resets to the prior value on exit so
    nested / concurrent contexts don't leak.
    """
    token = _current_workspace_id.set(workspace_id)
    try:
        yield
    finally:
        _current_workspace_id.reset(token)


AGENT_KIND_SERVER = "server"
AGENT_KIND_USER = "user"

POLICY_SCOPE_DEFAULT = "default"
POLICY_SCOPE_SESSION = "session"


class SqlAgent(OmnigentBase):
    """
    SQLAlchemy model for the ``agents`` table.

    Each row represents a registered agent in the system.

    :param id: Unique agent identifier, e.g. ``"ag_0f1a2b3c..."``.
    :param created_at: Unix epoch seconds when the agent was created.
    :param name: Human-readable agent name. Registered template
        agents require unique names; session-scoped copies may reuse
        the same name across different sessions.
    :param bundle_location: Artifact store key for the current bundle.
        Content-addressed (SHA-256 hex), e.g.
        ``"ag_abc123/a1b2c3d4e5f6..."``.
    :param version: Monotonic version counter. Starts at 1, incremented
        on each update via ``PUT /api/agents/{id}``.
    :param kind: ``"server"`` for server-wide agents (built-ins, ``--agent``);
        ``"user"`` for agents users upload or install.
    :param description: Optional free-text description of the agent's
        purpose. ``None`` when not provided.
    :param updated_at: Unix epoch seconds of the last update, or
        ``None`` if the agent has never been updated.
    :param created_by: Identity of the user who created a session-scoped
        agent, used to restrict agent-code mutation to its owner. ``None``
        for template agents, single-user mode, and rows created before this
        column existed (an unowned session-scoped agent is admin-only to
        mutate).
    :param project_id: The project a project-scoped agent belongs to, or
        ``None`` for a personal or server agent. Only Factory code uses it, and
        some databases don't have the column yet, so ordinary agent queries
        must never name it. The column is deferred: agent reads don't select
        it, Factory code loads it with ``undefer``, and reading it without
        loading it raises an error instead of running another query. It has no
        default, and ``evaluates_none()`` leaves it out of an INSERT when it
        isn't set; otherwise SQLAlchemy writes an explicit NULL for every
        nullable column without a default. Setting it, even to ``None``, still
        writes it.
    """

    __tablename__ = "agents"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(256))
    bundle_location: Mapped[str] = mapped_column(String(512))
    version: Mapped[int] = mapped_column(Integer, default=1)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # AGENT_KIND: server=1, user=2). The store converts to/from the
    # string name at the row↔entity boundary.
    kind: Mapped[int] = mapped_column(SmallInteger)
    description: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Owner of a user agent (the creating user). Gates agent-code mutation to
    # the owner; NULL for server agents and pre-migration rows (an unowned
    # user agent is admin-only).
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # The project a project-scoped agent belongs to; NULL for a personal or server
    # agent. Relates to ``projects.id`` with no database foreign key. Ordinary
    # agent queries never name it; see the class docstring.
    project_id: Mapped[str | None] = mapped_column(
        Uuid16().evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_agents_kind"),
        Index("ix_agents_created_at", "workspace_id", "created_at", "id"),
        # Template agents have unique names; session-scoped agents (kind=2)
        # may reuse the same name. That "unique only within the template set"
        # rule can't be a partial unique index (MySQL has none), so it is
        # enforced in the store (SqlAlchemyAgentStore.create). This plain index
        # backs the (workspace_id, name, kind) lookup that check and get_by_name
        # do — kind is included so the seek skips same-named session copies
        # straight to the template row.
        Index("ix_agents_name", "workspace_id", "name", "kind", "id"),
        # Keyset listing of one user's own agents, newest first: equality on
        # kind and created_by, order on created_at, primary-key tie-break.
        Index(
            "ix_agents_kind_owner_created",
            "workspace_id",
            "kind",
            "created_by",
            "created_at",
            "id",
        ),
        # One owner's agents split by project, each newest first: personal agents
        # (``project_id IS NULL``) and one project's agents.
        Index(
            "ix_agents_owner_project_created",
            "workspace_id",
            "kind",
            "created_by",
            "project_id",
            "created_at",
            "id",
        ),
    )


class SqlFile(OmnigentBase):
    """
    SQLAlchemy model for the ``files`` table.

    Each row represents an uploaded file tracked by the system.

    :param id: Unique file identifier, e.g. ``"file_a1b2c3d4..."``.
    :param created_at: Unix epoch seconds when the file record was
        created.
    :param filename: Original filename as provided by the uploader,
        max 512 characters. e.g. ``"report.pdf"``.
    :param bytes: Size of the file in bytes.
    :param content_type: MIME type of the file, e.g.
        ``"application/pdf"``. ``None`` when not provided.
    :param blob_key: Artifact-store key for this row's bytes. Normally
        equals ``id``; a forked row points it at the source row's blob
        so the fork shares the bytes instead of duplicating them.
        NULL on pre-``blob_key`` rows, read as ``COALESCE(blob_key, id)``.
    """

    __tablename__ = "files"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(512))
    bytes: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(256), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Artifact-store key for the bytes. NULL means "under id" (pre-blob_key
    # rows); a fork copy sets it to the source's blob so many rows share one
    # blob. Read as COALESCE(blob_key, id); reference-count it before deleting
    # the blob so a fork's shared bytes survive the source's deletion.
    blob_key: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Opaque JSON metadata about the original upload; never SQL-filtered.
    source_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # Files are only ever listed per session (WHERE session_id = ?),
        # so a session-scoped composite is the only index needed. There is
        # no session-less "all files" listing.
        Index(
            "ix_files_session_id_created_at",
            "workspace_id",
            "session_id",
            "created_at",
            "id",
        ),
    )


class SqlUser(OmnigentBase):
    """
    SQLAlchemy model for the ``users`` table.

    Each row represents a user. In header / OIDC modes, ``id`` is
    the upstream identity (email or ``"local"``); the row is
    upserted on first sight and ``password_hash`` stays ``NULL``.
    In ``accounts`` mode, rows are created explicitly by the admin
    or via invite redemption with a populated ``password_hash``.

    :param id: User identifier — email in header/OIDC modes, chosen
        username in accounts mode, ``"local"`` in single-user.
    :param is_admin: When ``True``, the user bypasses all
        permission checks. ``False`` by default.
    :param password_hash: argon2id hash of the user's password.
        ``NULL`` for users created via header/OIDC modes (their
        password is the upstream IdP's).
    :param created_at: Unix epoch seconds when the row was inserted.
        Populated for accounts-mode users; ``NULL`` for legacy rows
        backfilled by the original permissions migration.
    :param last_login_at: Unix epoch seconds of the most recent
        successful ``/auth/login`` (accounts mode). ``NULL`` until
        the first login.
    """

    __tablename__ = "users"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    deleted_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_login_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


# Largest stored Otto settings value, in compressed bytes.
ASSISTANT_SETTINGS_MAX_STORED_BYTES = 4096


class SqlAssistantProfile(OmnigentBase):
    """
    SQLAlchemy model for the ``assistant_profiles`` table.

    One row per person: the person's Otto session and its settings. The session
    is NULL while the first one is being created, so two first opens never make two.

    :param owner_user_id: The person, e.g. ``"alice@example.com"``. Compared exactly.
    :param session_id: The current Otto session, or ``None`` while it is provisioned.
    :param enabled: Whether Otto is on for the person.
    :param last_seen_position: Exclusive transcript position the person has seen up to.
    :param updated_at: Unix epoch seconds of the last change, also the provisioning lease.
    """

    __tablename__ = "assistant_profiles"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # Owner ids compare exactly on MySQL too, as project_tickets.owner_id does.
    owner_user_id: Mapped[str] = mapped_column(
        String(128).with_variant(
            MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
        ),
        primary_key=True,
    )
    session_id: Mapped[str | None] = mapped_column(Uuid16().evaluates_none(), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    last_seen_position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Otto's per-person settings as opaque JSON; never filtered in SQL.
    settings: Mapped[str | None] = mapped_column(
        CompressedText(max_stored_bytes=ASSISTANT_SETTINGS_MAX_STORED_BYTES), nullable=True
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlAssistantNeedsYouOpen(OmnigentBase):
    """
    SQLAlchemy model for the ``assistant_needs_you_open`` table.

    The Needs-you items a person's list held at its last complete read, so metrics can tell
    when one clears. Rows are written only when the list changes; no content is kept.

    :param owner_user_id: The person, e.g. ``"alice@example.com"``. Compared exactly.
    :param item_key: The item's id, hashed to a fixed width.
    :param kind: The item's kind, e.g. ``"decision"``.
    :param waiting_since: When the item's source started waiting, epoch seconds.
    :param listed_at: When a read first listed the item, epoch seconds.
    """

    __tablename__ = "assistant_needs_you_open"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    owner_user_id: Mapped[str] = mapped_column(
        String(128).with_variant(
            MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
        ),
        primary_key=True,
    )
    item_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    waiting_since: Mapped[int] = mapped_column(BigInteger, nullable=False)
    listed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlPreference(OmnigentBase):
    """Named user preferences, scoped to a workspace and stored as opaque JSON."""

    __tablename__ = "preferences"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(CompressedText, nullable=False)


class SqlAccountToken(OmnigentBase):
    """
    SQLAlchemy model for the ``account_tokens`` table.

    Backs both invite tokens (admin-issued, allow self-serve
    registration) and magic-login tokens (CLI-minted, hand off a
    signed-in session into the web UI). Both have the same
    short-TTL single-use lifecycle, so they share one table.

    :param id: Opaque random token string (43+ URL-safe base64
        chars). This is the secret — the user presents it as a
        query param. Stored verbatim because we need
        constant-time lookup; rotation = delete + recreate.
    :param kind: ``"invite"`` (anyone can redeem; creates a new
        user) or ``"magic"`` (the bound ``user_id`` is signed in).
    :param user_id: For ``magic``, the user the token signs in as.
        For ``invite``, ``NULL`` (the username is chosen at
        redemption time).
    :param created_by: User id of the admin who issued an invite
        (``NULL`` for magic tokens, which are self-issued).
    :param created_at: Unix epoch seconds when the token was
        minted. ``expires_at = created_at + ttl_seconds``.
    :param expires_at: Unix epoch seconds when the token stops
        being redeemable. Single-use enforcement is via
        ``redeemed_at``, this just bounds the window.
    :param redeemed_at: Unix epoch seconds when the token was
        consumed. ``NULL`` until then. After being set, the token
        is dead — redeem checks this column atomically.
    :param invited_is_admin: For invite tokens, whether the
        resulting user should be created with admin rights. False
        for magic tokens.
    """

    __tablename__ = "account_tokens"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ACCOUNT_TOKEN_KIND: invite=1, magic=2). The store converts to/from
    # the string name at the row↔entity boundary.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    redeemed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invited_is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_account_tokens_kind"),
        Index("ix_account_tokens_expires_at", "workspace_id", "expires_at", "id"),
    )


class SqlConnection(OmnigentBase):
    """
    SQLAlchemy model for the ``connections`` table.

    One row per ``(workspace_id, user_id, provider, account_id)`` recording a
    user's connected third-party integration (GitHub App today; MCP connectors
    later). Backs the "Connect …" flows and the per-user sandbox credential
    broker that vends the secret to managed sandboxes on demand.

    The secret material is stored as one encrypted JSON blob
    (:attr:`secret_enc`, AWS KMS ciphertext via
    :class:`omnigent.stores.credential_store.secret_cipher.KmsSecretCipher`)
    so any provider's secret shape fits without a schema change — plaintext
    never touches the database.
    Non-secret provider metadata (login, ids, scopes, expiries) lives in
    :attr:`metadata_json`. See ``designs/CREDENTIAL_STORE.md``.

    :param user_id: The omnigent user the connection belongs to —
        email in header/OIDC modes, username in accounts mode.
    :param provider: Integration provider key, e.g. ``"github"``.
    :param account_id: Provider account discriminator; ``""`` for the user's
        single account for that provider (in the PK so multi-account needs no
        migration).
    :param secret_enc: Encrypted JSON secret blob (all secret material).
    :param metadata_json: Non-secret provider metadata as a JSON object.
    :param created_at: Unix epoch seconds the connection was first made.
    :param updated_at: Unix epoch seconds of the last refresh/reconnect.
    """

    __tablename__ = "connections"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(
        String(128), primary_key=True, nullable=False, server_default=""
    )
    # Both plain Text, deliberately (not CompressedText): secret_enc is KMS
    # ciphertext (base64) — high-entropy, so compression buys nothing — and
    # metadata_json is a small fixed set of provider fields (login, ids, scopes,
    # expiries), far below the size where zstd's framing overhead pays off.
    # Neither is filtered or pattern-matched in SQL.
    secret_enc: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlDeviceGrant(OmnigentBase):
    """
    SQLAlchemy model for the ``device_grants`` table.

    Backs the generic OAuth 2.0 Device Authorization Grant (RFC 8628) —
    any browserless client (the Slack integration is the first, but the
    mechanism is not Slack-specific) obtains a delegated, per-user access
    token without a user credential passing through the client. One row per
    device-authorization request; it moves ``pending`` → ``approved`` /
    ``denied`` (browser consent) → ``redeemed`` (token issued) and can be
    ``revoked`` at any time.

    Secrets are stored **hashed** (never raw): the client's ``device_code``
    and the current ``refresh_token`` are HMAC-SHA256 digests, so a
    database read cannot recover a usable token.

    :param id: Opaque grant id (also the ``grant_id`` JWT claim on issued
        access tokens, used for revocation).
    :param device_code_hash: HMAC-SHA256 hex digest of the secret
        ``device_code`` the client polls with. Never store the raw code.
    :param user_code: Short human-readable code shown on the verification
        page (also carried in ``verification_uri_complete``).
    :param status: ``pending`` / ``approved`` / ``denied`` / ``redeemed`` /
        ``revoked`` (see :data:`omnigent.db.enum_codecs.DEVICE_GRANT_STATUS`).
    :param client_id: The RFC 8628 client identifier — a public string
        naming the requesting application (e.g. ``"slack"``), the same for
        every grant that application initiates. Shown on the consent page
        and recorded in the issued token's ``act`` claim for audit.
        Display/audit only — not a security-decision key.
    :param user_id: The Omnigent identity that approved the grant, set at
        consent time. ``NULL`` while pending. The delegated token's ``sub``.
    :param refresh_token_hash: HMAC-SHA256 hex digest of the current
        refresh token. Rotated on every refresh; a presented token that no
        longer matches (and isn't the current one) is a reuse signal that
        revokes the grant.
    :param created_at: Unix epoch seconds when the grant was created.
    :param expires_at: Unix epoch seconds after which the ``device_code``
        can no longer be exchanged (the authorization request expires).
    :param approved_at: Unix epoch seconds when the grant was approved,
        starting its absolute lifetime clock. ``NULL`` until approved.
        Refresh is refused once ``approved_at`` is older than the absolute
        max lifetime, forcing periodic re-consent.
    :param last_polled_at: Unix epoch seconds of the last token-poll,
        used to enforce the RFC 8628 ``interval`` / ``slow_down``.
    """

    __tablename__ = "device_grants"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    device_code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    user_code: Mapped[str] = mapped_column(String(32), nullable=False)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # DEVICE_GRANT_STATUS). The store converts to/from the name at the
    # row↔entity boundary.
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    client_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Digest of the just-superseded refresh token, kept only so a replay
    # of the previous token can be recognised as reuse (token theft) and
    # revoke the grant. Cleared on revoke.
    prev_refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    approved_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_polled_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN (1, 2, 3, 4, 5)", name="ck_device_grants_status"),
        # Poll path looks up by device_code_hash; a top-level index keeps it
        # a point lookup rather than a partition scan.
        Index("ix_device_grants_device_code_hash", "workspace_id", "device_code_hash"),
        Index("ix_device_grants_user_code", "workspace_id", "user_code"),
        Index("ix_device_grants_expires_at", "workspace_id", "expires_at", "id"),
        # Refresh + revoke look up by the current / previous refresh-token
        # digest; index both so those paths stay point lookups.
        Index("ix_device_grants_refresh_hash", "workspace_id", "refresh_token_hash"),
        Index("ix_device_grants_prev_refresh_hash", "workspace_id", "prev_refresh_token_hash"),
    )


class SqlSessionPermission(OmnigentBase):
    """
    SQLAlchemy model for the ``session_permissions`` table.

    Junction table mapping ``(user_id, conversation_id)`` to a
    numeric permission level. PK is ``(user_id, conversation_id)``
    — optimized for the hot path ("list sessions I can access"
    = prefix scan on ``user_id``).

    The ``"__public__"`` sentinel ``user_id`` represents public
    read access to a session.

    :param user_id: The grantee, e.g. ``"alice@example.com"``
        or ``"__public__"`` for public access.
    :param conversation_id: The session being shared, e.g.
        ``"conv_e4f5a6b7..."``.
    :param level: Numeric permission level: ``1`` = read,
        ``2`` = edit, ``3`` = manage. Each level subsumes the
        ones below it (comparison is ``>=``).
    """

    __tablename__ = "session_permissions"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(
        String(128),
        primary_key=True,
    )
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    level: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("level IN (1, 2, 3, 4)", name="ck_session_permissions_level"),
        # Lookups by conversation (get_session_owner) filter workspace_id +
        # conversation_id; user_id trails to complete the PK.
        Index(
            "ix_session_permissions_conversation_id",
            "workspace_id",
            "conversation_id",
            "user_id",
        ),
    )


# Largest stored value of a new compressed column: under the 16 KiB per-value
# limit in docs/DATABASE_BEST_PRACTICES.md, which forbids exactly 16,384 bytes.
MAX_STORED_VALUE_BYTES = 16 * 1024 - 1
WORKFLOW_DESCRIPTION_MAX_STORED_BYTES = 2000


def _on_sqlite_family(
    ddl: BaseDDLElement,
    target: SchemaItem | str,
    bind: Connection | None,
    tables: list[Table] | None = None,
    state: Any | None = None,
    *,
    dialect: Dialect,
    compiler: DDLCompiler | None = None,
    checkfirst: bool = False,
) -> bool:
    """
    Whether DDL runs on SQLite or Cloudflare D1, which serves SQLite.

    Neither enforces declared column types, so a size or type bound needs a
    CHECK there.

    :param dialect: The dialect running the DDL, e.g. ``"sqlite"``.
    :returns: ``True`` for those two dialects.
    """
    del ddl, target, bind, tables, state, compiler, checkfirst
    return dialect.name in ("sqlite", "cloudflare_d1")


def sqlite_value_checks(
    table: str,
    *,
    text_chars: dict[str, int] | None = None,
    binary_bytes: dict[str, int] | None = None,
    uuids: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> tuple[CheckConstraint, ...]:
    """
    SQLite and D1 CHECKs that bound what they store, since they enforce neither
    declared lengths nor types. Other engines enforce the column types instead.

    :param table: Table name, used to name each constraint.
    :param text_chars: String columns and their declared character lengths, each
        capped at four bytes per character.
    :param binary_bytes: Binary columns and their byte caps.
    :param uuids: ``Uuid16`` columns, which hold exactly 16 bytes.
    :param integers: Integer columns.
    :returns: One CHECK per bound, each allowing NULL.
    """
    bounds = [
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {chars * 4}", "bytes")
            for column, chars in (text_chars or {}).items()
        ),
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {limit}", "bytes")
            for column, limit in (binary_bytes or {}).items()
        ),
        *((column, f"length(CAST({column} AS BLOB)) = 16", "uuid") for column in uuids),
        *((column, f"typeof({column}) = 'integer'", "integer") for column in integers),
    ]
    return tuple(
        CheckConstraint(
            f"{column} IS NULL OR {condition}", name=f"ck_{table}_{column}_{suffix}"
        ).ddl_if(callable_=_on_sqlite_family)
        for column, condition, suffix in bounds
    )


# Largest stored ``memories.content`` and ``memories.description`` envelopes,
# framing included. Content stays under the 16 KB per-value limit for new columns;
# a description is 512 characters of up to four bytes each, plus framing.
MEMORY_CONTENT_MAX_STORED_BYTES = 16_383
MEMORY_DESCRIPTION_MAX_STORED_BYTES = 2_100
# The owner's id within its ``actor_type``: for a user, up to the 128 characters
# other tables store for a user id.
MEMORY_ACTOR_ID_MAX_LENGTH = 128
# Exact comparison on MySQL, whose default collation ignores case and accents and
# would let two owners share one memory.
_MEMORY_ACTOR_ID = String(MEMORY_ACTOR_ID_MAX_LENGTH).with_variant(
    MySQLVarchar(MEMORY_ACTOR_ID_MAX_LENGTH, charset="utf8mb4", collation="utf8mb4_0900_bin"),
    "mysql",
)
# Byte-order comparison without trailing-space padding on every engine (SQLite and
# CockroachDB compare bytes by default), so each distinct path is its own key and
# the paths under a prefix form one contiguous primary-key range.
_MEMORY_PATH = (
    String(512)
    .with_variant(MySQLVarchar(512, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql")
    .with_variant(PGVarchar(512, collation="C"), "postgresql")
)


class SqlMemory(OmnigentBase):
    """
    Long-term memory entries, one row per ``(workspace, actor type, actor, path)``.

    :param workspace_id: Tenant scope; stamped from :func:`current_workspace_id`.
    :param actor_type: Kind of owner, as a ``MEMORY_ACTOR_TYPE`` code (``1`` for
        a user, ``2`` for a project).
    :param actor_id: The owner's id within its type, e.g. ``"alice"``.
    :param path: Absolute entry path, e.g. ``"/projects/api/gotchas"``, compared
        byte for byte.
    :param content: Entry body, in an opaque storage envelope.
    :param description: One-line summary returned with listings, in an opaque
        storage envelope.
    :param created_at: Unix epoch seconds of the first write.
    :param updated_at: Unix epoch seconds of the last write.
    """

    __tablename__ = "memories"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    actor_type: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    actor_id: Mapped[str] = mapped_column(_MEMORY_ACTOR_ID, primary_key=True)
    path: Mapped[str] = mapped_column(_MEMORY_PATH, primary_key=True)
    content: Mapped[str] = mapped_column(
        EnvelopedText(MEMORY_CONTENT_MAX_STORED_BYTES), nullable=False
    )
    description: Mapped[str | None] = mapped_column(
        EnvelopedText(MEMORY_DESCRIPTION_MAX_STORED_BYTES), nullable=True
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        # MEMORY_ACTOR_TYPE codes: user, project.
        CheckConstraint("actor_type IN (1, 2)", name="ck_memories_owner_type"),
        # SQLite ignores declared lengths and types, so bound every column there:
        # strings at up to four bytes per character, envelopes at their stored size.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'", name="ck_memories_workspace_id_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            f"length(CAST(actor_id AS BLOB)) <= {4 * MEMORY_ACTOR_ID_MAX_LENGTH}",
            name="ck_memories_actor_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(path AS BLOB)) <= 2048", name="ck_memories_path_bytes"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            f"length(CAST(content AS BLOB)) <= {MEMORY_CONTENT_MAX_STORED_BYTES}",
            name="ck_memories_content_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "description IS NULL OR "
            f"length(CAST(description AS BLOB)) <= {MEMORY_DESCRIPTION_MAX_STORED_BYTES}",
            name="ck_memories_description_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(created_at) = 'integer'", name="ck_memories_created_at_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(updated_at) = 'integer'", name="ck_memories_updated_at_integer"
        ).ddl_if(callable_=_on_sqlite_family),
    )


class SqlConversationMetadata(OmnigentBase):
    """
    SQLAlchemy model for the ``omnigent_conversation_metadata`` table.

    Omnigent-side operational state for a conversation: runner/host
    bindings, native-session linkage, policy accumulators, and launch
    arguments. Paired 1-to-1 with :class:`SqlConversation` by
    ``(workspace_id, id)``; rows are created and deleted together.
    """

    __tablename__ = "omnigent_conversation_metadata"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Enum stored as a stable int code (CONVERSATION_KIND: default=1, sub_agent=2).
    kind: Mapped[int] = mapped_column(SmallInteger, default=1)
    runner_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Set once the session is bound to a runner that holds session credentials, and never
    # cleared: from then on a claim to be this session needs its credential. NULL is false.
    requires_session_credential: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Bumped whenever the bound runner changes; part of the session credential.
    session_credential_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # No FK: host records are managed outside this table.
    host_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    sub_agent_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_summary: Mapped[str | None] = mapped_column(String(128), nullable=True)
    external_session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_state: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    session_usage: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    # JSON-encoded provider binding and model catalog captured at session creation.
    inference_snapshot: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    # JSON-encoded list of strings. NULL for non-native sessions.
    terminal_launch_args: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    # Required when host_id is set; enforced by check constraint below.
    workspace: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Live-state columns, written by the replica holding the runner
    # tunnel so any replica can serve the sidebar's live fields.
    # Writes must never bump conversations.updated_at (it drives
    # sidebar ordering).
    # Epoch seconds the bound runner's tunnel was last seen alive;
    # runner_online is derived from freshness (like host_is_live).
    runner_last_seen: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Last relay-observed turn status (enum_codecs.SESSION_LIVE_STATUS);
    # NULL means no relay has ever reported on this session.
    live_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Outstanding elicitation (approval-prompt) count; NULL = never written.
    pending_elicitation_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Whether the agent's work outlives its ended turn, e.g. a background shell;
    # NULL = never written.
    background_work_running: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # When the bound runner decided that value, in its own epoch nanoseconds;
    # NULL = never written.
    background_work_reported_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Why a running session's agent is parked on a terminal prompt; NULL = not parked.
    blocked_on: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # A person wrote to the session and the turn answering them hasn't ended.
    attention_pending: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Epoch seconds the session last needed its owner's eyes: the end of a
    # person-started turn or a request for human input. NULL = never.
    attention_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # First-class project membership. Relates to projects.id; no DB FK
    # (Rule R032). NULL = unfiled. Coexists with the implicit ``omni_project``
    # label via the store's dual-read until labels are consolidated.
    project_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Independent peers share a stable ID; NULL means a standalone session.
    family_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # JSON document of the session's linked pull requests and pending unlinks,
    # kept under 16,384 stored bytes by SessionPullRequestStore; NULL = none
    # reported. Deferred so whole-row reads (e.g. the session list) skip it.
    pull_requests: Mapped[str | None] = mapped_column(CompressedText, nullable=True, deferred=True)
    # The session whose Workspace rail lists this side chat; NULL = not a side chat.
    # No DB FK (Rule R032).
    side_chat_parent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_conversation_metadata_kind"),
        CheckConstraint(
            "host_id IS NULL OR workspace IS NOT NULL",
            name="ck_conversation_metadata_workspace_required_for_host",
        ),
        # SQLite ignores VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "blocked_on IS NULL OR length(CAST(blocked_on AS BLOB)) <= 512",
            name="ck_conversation_metadata_blocked_on_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite stores any value in a BOOLEAN column, so it could hold a long string.
        CheckConstraint(
            "background_work_running IS NULL OR background_work_running IN (0, 1)",
            name="ck_conversation_metadata_running_boolean",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite stores any value in a BIGINT column, so it could hold a long string.
        CheckConstraint(
            "background_work_reported_at IS NULL "
            "OR typeof(background_work_reported_at) = 'integer'",
            name="ck_conversation_metadata_reported_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "attention_pending IS NULL OR attention_pending IN (0, 1)",
            name="ck_conversation_metadata_attention_pending_boolean",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "attention_at IS NULL OR typeof(attention_at) = 'integer'",
            name="ck_conversation_metadata_attention_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Supports list_conversations_by_runner_id and get_runner_ids.
        Index("ix_conversation_metadata_runner_id", "workspace_id", "runner_id", "id"),
        Index("ix_conversation_metadata_host_id", "workspace_id", "host_id", "id"),
        # "list sessions in project X" + per-project counts (GROUP BY project_id).
        Index("ix_conversation_metadata_project_id", "workspace_id", "project_id", "id"),
        # Lists a session's side chats on any device, in id order.
        Index(
            "ix_conversation_metadata_side_chat_parent_id",
            "workspace_id",
            "side_chat_parent_id",
            "id",
        ),
        Index("ix_conversation_metadata_family_id", "workspace_id", "family_id", "id"),
    )


class SqlProject(OmnigentBase):
    """
    SQLAlchemy model for the ``projects`` table.

    A user-defined, owner-private container that groups sessions (see
    ``designs/PROJECTS_PRD.md``). A project row exists independently of its
    member sessions, so it can be empty, renamed, and carry its own config —
    the things the implicit ``omni_project`` label could not. Session
    membership lives on ``omnigent_conversation_metadata.project_id``, not
    here; there is no DB foreign key (Rule R032).

    Ownership is stamped on the row via ``user_id`` (like ``scheduled_tasks``),
    not derived from a permission table the way session ownership is. The owner
    may share the project with other users (``project_shares``).

    :param id: Uuid16 primary key (bare 32-char hex in Python).
    :param name: Human-readable project name; unique per owner, enforced in the
        store (``_name_taken``) rather than by a DB constraint — see
        ``__table_args__``.
    :param user_id: Owning user, or ``None`` in single-user mode.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None``.
    """

    __tablename__ = "projects"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Owning user identity. String(128) matches session_permissions.user_id and
    # every other user-identity column in this schema.
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Default session settings as a compact JSON object (host/workspace/harness/
    # model/reasoning_effort/git base-branch, …), or NULL for "no defaults". The
    # keys are an opaque, client-owned vocabulary: the value is read and written
    # whole with the row and never filtered in SQL, so new keys need no schema
    # change. Stored values are hints the new-chat dialog pre-fills and the user
    # can always override. Opaque and never SQL-filtered — stored compressed
    # (CompressedText).
    config: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    main_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Read-only rollout fallback; remove after the 0.25 compatibility window.
    legacy_orchestrator_session_id: Mapped[str | None] = mapped_column(
        "orchestrator_session_id", Uuid16(), nullable=True
    )
    # Board definitions are a single bounded document, separate from session defaults.
    ticket_stages: Mapped[dict[str, Any] | None] = mapped_column(
        EnvelopedJSON(16383), nullable=True
    )
    # Owner-written guidance loaded into every project session; NULL means none.
    mandate: Mapped[str | None] = mapped_column(
        EnvelopedText(PROJECT_MANDATE_MAX_STORED_BYTES, max_text_bytes=PROJECT_MANDATE_MAX_BYTES),
        nullable=True,
    )
    # Proposed mandate additions awaiting the owner; never part of any instructions.
    mandate_proposals: Mapped[list[dict[str, Any]] | None] = mapped_column(
        EnvelopedJSON(MANDATE_PROPOSALS_MAX_STORED_BYTES), nullable=True
    )

    __table_args__ = (
        # "list my projects" — prefix scan on (workspace_id, user_id) with
        # created_at in the key so the ORDER BY created_at, id is served by the
        # index (no filesort). Personal display order lives in preferences.
        #
        # Also covers the two name lookups via its (workspace_id, user_id)
        # prefix: the store's ``_name_taken`` probe and the ``?project=<name>``
        # member join. Both then filter ``name`` over the owner's handful of
        # rows, so neither needs a name-leading index of its own.
        #
        # There is deliberately NO unique index on (workspace_id, user_id, name).
        # Per-owner name uniqueness is a store-level check (``_name_taken``), not
        # a DB constraint: it never held for single-user mode anyway (``user_id``
        # is NULL there and SQL treats NULLs as distinct), and ``name`` is
        # mutable, so a unique key over it is maintained on every rename. The
        # cost is that two concurrent creates/renames to the same name can both
        # land; the member join already tolerates duplicate names by
        # construction, since it unions first-class members with label-projects
        # matched on the same string.
        Index(
            "ix_projects_user_id",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
    )


# Byte caps for the project ticket board's storage envelopes, framing included.
PROJECT_TICKET_TITLE_MAX_STORED_BYTES = 1_024
PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES = 16_383
PROJECT_TICKET_LABELS_MAX_STORED_BYTES = 4_096
PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES = 2_048
# Up to 32 related ticket IDs, packed as 16 raw bytes each.
PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES = 1_024
PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES = 16_383
PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES = 2_048
PROJECT_IDENTITY_NAME_MAX_STORED_BYTES = 1_024
PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES = 16_383
PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES = 16_383


class SqlProjectTicket(OmnigentBase):
    """
    SQLAlchemy model for the ``project_tickets`` table.

    A project-owned unit of work on the project's board. Its activity and linked
    sessions live in ``project_ticket_events`` and ``project_ticket_sessions``;
    the application deletes them with the ticket (no DB foreign key, Rule R032).
    Only the gated project ticket board reads or writes this table.

    :param stage_id: ID from the project's stage list in ``projects.config``.
    :param labels: ``[{"key", "value"}]`` labels, stored in the ``tags`` column.
    :param related_ids: Related ticket IDs packed as 16 raw bytes each, or NULL.
    :param comment_count: Comments in the ticket's activity, kept by the store.
    :param next_event_position: Position the next activity event takes.
    """

    __tablename__ = "project_tickets"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    title: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_TICKET_TITLE_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    description: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    stage_id: Mapped[str] = mapped_column(String(64), nullable=False)
    labels: Mapped[list[dict[str, str]]] = mapped_column(
        "tags",
        EnvelopedJSON(PROJECT_TICKET_LABELS_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    related_ids: Mapped[bytes | None] = mapped_column(
        BoundedBinary(PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES), nullable=True
    )
    latest_update: Mapped[str] = mapped_column(
        EnvelopedText(
            PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    # Who asked for the work: a user ID, or another requester reference.
    requested_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    comment_count: Mapped[int] = mapped_column(Integer, nullable=False)
    next_event_position: Mapped[int] = mapped_column(Integer, nullable=False)
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # Maintained on ticket writes; ordinary reads defer these until filtered lanes ship.
    # Owner ids compare exactly on MySQL too. Its default collation ignores case
    # and accents, so one owner filter or lane could match several people.
    owner_id: Mapped[str | None] = mapped_column(
        # with_variant drops the evaluates_none flag, so set the flag last.
        String(256)
        .with_variant(MySQLVarchar(256, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql")
        .evaluates_none(),
        nullable=True,
    )
    assignee_id: Mapped[str | None] = mapped_column(
        Uuid16().evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )
    kind: Mapped[str | None] = mapped_column(
        String(64).evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )
    # Legacy status code the feature-branch board still writes for older binaries; Factory
    # writes leave the server default (open).
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    completion_summary: Mapped[str | None] = mapped_column(
        EnvelopedText(8192, domain=FACTORY_ENVELOPE_DOMAIN), nullable=True
    )
    plan: Mapped[str | None] = mapped_column(
        EnvelopedText(16383, domain=FACTORY_ENVELOPE_DOMAIN), nullable=True
    )
    review_summary: Mapped[str | None] = mapped_column(
        EnvelopedText(8192, domain=FACTORY_ENVELOPE_DOMAIN), nullable=True
    )
    # The workspace-wide short ticket number the feature-branch board gives out; NULL on
    # tickets Factory created.
    number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "project_tickets",
            text_chars={"stage_id": 64, "requested_by": 256, "owner_id": 256, "kind": 64},
            binary_bytes={
                "title": PROJECT_TICKET_TITLE_MAX_STORED_BYTES,
                "description": PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES,
                "tags": PROJECT_TICKET_LABELS_MAX_STORED_BYTES,
                "related_ids": PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES,
                "latest_update": PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES,
            },
            uuids=("project_id", "id", "assignee_id"),
            integers=(
                "workspace_id",
                "status",
                "number",
                "comment_count",
                "next_event_position",
                "created_at",
                "updated_at",
            ),
        ),
        # A project's tickets, newest first.
        Index("ix_project_tickets_created", "workspace_id", "project_id", "created_at", "id"),
        Index("ux_project_tickets_number", "workspace_id", "number", unique=True),
        Index(
            "ix_project_tickets_status", "workspace_id", "project_id", "status", "created_at", "id"
        ),
        # One board column: a project's tickets in one stage, newest first.
        Index(
            "ix_project_tickets_stage",
            "workspace_id",
            "project_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_owner",
            "workspace_id",
            "project_id",
            "owner_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_assignee",
            "workspace_id",
            "project_id",
            "assignee_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_kind",
            "workspace_id",
            "project_id",
            "kind",
            "stage_id",
            "created_at",
            "id",
        ),
    )


class SqlProjectTicketEvent(OmnigentBase):
    """
    SQLAlchemy model for the ``project_ticket_events`` table.

    One entry in a ticket's activity. Its content is immutable; the delivery worker
    updates ``notification_state`` and the payload's reserved handoff metadata.

    :param position: The event's order within its ticket, from 0.
    :param kind: Event kind code, owned by the ticket store.
    :param user_id: The person who acted, or NULL for an agent.
    :param session_id: The acting session, or NULL.
    :param agent_id: The acting session's agent, or NULL.
    :param payload: The event's content as one storage envelope.
    :param notification_state: Delivery state code, owned by the ticket store.
    """

    __tablename__ = "project_ticket_events"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(
            PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    notification_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "project_ticket_events",
            text_chars={"user_id": 128},
            binary_bytes={"payload": PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES},
            uuids=("project_id", "ticket_id", "id", "session_id", "agent_id"),
            integers=("workspace_id", "position", "kind", "created_at", "notification_state"),
        ),
        # A ticket's activity in order.
        Index(
            "ix_project_ticket_events_position",
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ),
        # A ticket's latest event of one kind.
        Index(
            "ix_project_ticket_events_kind",
            "workspace_id",
            "project_id",
            "ticket_id",
            "kind",
            "position",
            "id",
        ),
        # The delivery worker's bounded page of undelivered events, across workspaces.
        Index(
            "ix_project_ticket_events_notification",
            "notification_state",
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ),
    )


class SqlProjectTicketSession(OmnigentBase):
    """
    SQLAlchemy model for the ``project_ticket_sessions`` table.

    A session linked to a ticket in the same project. The link never owns the
    session or its history; reads page through the primary-key prefix.

    :param involvement: What the session contributes, or NULL.
    """

    __tablename__ = "project_ticket_sessions"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    involvement: Mapped[str | None] = mapped_column(
        EnvelopedText(
            PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=True,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_project_ticket_sessions_created",
            "workspace_id",
            "project_id",
            "ticket_id",
            "created_at",
            "session_id",
        ),
        *sqlite_value_checks(
            "project_ticket_sessions",
            binary_bytes={"involvement": PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES},
            uuids=("project_id", "ticket_id", "session_id"),
            integers=("workspace_id", "created_at"),
        ),
    )


class SqlProjectIdentity(OmnigentBase):
    """
    SQLAlchemy model for the ``project_identities`` table.

    A project's named, persistent role. Its sessions are ordinary conversations.
    The project's Lead is the row with a reserved ``id``, so the primary key allows
    at most one Lead per project.

    :param instructions: What this role does in this project. Guidance for the
        agent in every project belongs with the agent, not here.
    :param session_overrides: Sparse JSON overlay on ``projects.config`` for this
        role's sessions, using that column's key vocabulary, or NULL to inherit
        every project default. Read and written whole, never filtered in SQL.
    :param agent_id: The agent definition the role runs, or NULL for the project default.
    :param active_session_id: The one session currently working as this role, or NULL.
    :param created_by_session_id: The agent session that created the role, or NULL
        for one the owner made, which agents may not edit.
    """

    __tablename__ = "project_identities"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_IDENTITY_NAME_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    instructions: Mapped[str] = mapped_column(
        EnvelopedText(
            PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    session_overrides: Mapped[str | None] = mapped_column(
        CompressedText(
            max_stored_bytes=PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES,
            bounded_binary=True,
        ),
        nullable=True,
    )
    active_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_by_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Unix epoch seconds; ``updated_at`` is NULL until the first edit.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Feature-branch board settings for the role's sessions.
    model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    effort: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The role's "Owns / Doesn't own" lists: {"owns": [...], "excludes": [...]}; NULL for none.
    scope: Mapped[dict[str, list[str]] | None] = mapped_column(
        EnvelopedJSON(PROJECT_IDENTITY_SCOPE_MAX_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=True,
    )
    # The seat's project-scoped agent (an ``agents`` row), or NULL until it is made.
    project_agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "project_identities",
            binary_bytes={
                "name": PROJECT_IDENTITY_NAME_MAX_STORED_BYTES,
                "instructions": PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES,
                "session_overrides": PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES,
            },
            uuids=("project_id", "id", "active_session_id", "created_by_session_id", "agent_id"),
            integers=("workspace_id", "created_at", "updated_at"),
        ),
        # A project's roles in creation order.
        Index("ix_project_identities_created", "workspace_id", "project_id", "created_at", "id"),
    )


class SqlProjectShare(OmnigentBase):
    """
    SQLAlchemy model for the ``project_shares`` table.

    One row per user a project is shared with, read only by the default project
    access provider. Deployments with their own access control leave it empty.
    The owner is never stored here.

    :param level: The permission level granted. No CHECK constraint: the access
        provider owns the set of valid levels.
    :param created_by: The user who granted the share, or NULL.
    """

    __tablename__ = "project_shares"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # String(128) matches session_permissions.user_id.
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Board shares written with only ``role`` default to edit level (2). Python-side, so the
    # migrated table, which has no SQL default here, matches the models.
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # The feature-branch board's ``member`` or ``manager``.
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="member", server_default="member"
    )

    __table_args__ = (
        *sqlite_value_checks(
            "project_shares",
            text_chars={"user_id": 128, "created_by": 128},
            uuids=("project_id",),
            integers=("workspace_id", "level", "created_at"),
        ),
        # The projects shared with one user, for "shared with me" pages.
        Index("ix_project_shares_user", "workspace_id", "user_id", "project_id"),
    )


class SqlProjectTicketCounter(OmnigentBase):
    """The last ticket number a workspace gave out. Numbers are never reused."""

    __tablename__ = "project_ticket_counters"

    # Not auto-incrementing, so MySQL stores workspace 0 as given.
    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectTicketRead(OmnigentBase):
    """A viewer's last-seen activity position on one ticket; later positions read as new."""

    __tablename__ = "project_ticket_reads"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Single-user mode stores the reserved local user rather than NULL.
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seen_position: Mapped[int] = mapped_column(Integer, nullable=False)
    seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectMergedPr(OmnigentBase):
    """One counted merge in a project's "PRs merged": a PR, or a PR-less Merged ticket.

    Derived rows, recomputed per project from session PR panels and Merged-stage
    tickets (``omnigent.server.project_status_prs``); safe to drop and rebuild.
    """

    __tablename__ = "project_merged_prs"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Canonical PR URL, or ``ticket:<id>``; longer keys are stored as ``sha256:<hex>``.
    pr_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    # NULL for a PR stored as merged before merge times were recorded.
    merged_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    member_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Space-separated ids of the tickets and sessions that claim the merge.
    claimed_by: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_project_merged_prs_merged_at", "workspace_id", "project_id", "merged_at"),
    )


class SqlProjectMergedPrRefresh(OmnigentBase):
    """When a project's ``project_merged_prs`` rows were last computed; absent means never."""

    __tablename__ = "project_merged_pr_refreshes"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    refreshed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectCommitLineStats(OmnigentBase):
    """Lines a landed commit added and removed, generated files left out; set by a host."""

    __tablename__ = "project_commit_line_stats"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    sha: Mapped[str] = mapped_column(String(40), primary_key=True)
    added: Mapped[int] = mapped_column(Integer, nullable=False)
    removed: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_added: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_removed: Mapped[int] = mapped_column(Integer, nullable=False)
    files: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectKpiRevision(OmnigentBase):
    """One append-only revision of a project's KPI set; the highest revision is current."""

    __tablename__ = "project_kpi_revisions"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # 1, 2, 3... per project; the primary key makes concurrent appends collide.
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    kpis: Mapped[list[dict[str, Any]]] = mapped_column(EnvelopedJSON(16383), nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # The agent session that wrote it, or NULL for a person in the UI.
    created_by_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectRoleKpiRevision(OmnigentBase):
    """One append-only revision of a project role's KPI set; the highest revision is current.

    Kept apart from project revisions so a server that doesn't know roles never
    reads a role's set as the project's.
    """

    __tablename__ = "project_role_kpi_revisions"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    identity_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # 1, 2, 3... per role; the primary key makes concurrent appends collide.
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    kpis: Mapped[list[dict[str, Any]]] = mapped_column(EnvelopedJSON(16383), nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectIdentityProposal(OmnigentBase):
    """New persona text for a role, or a new Lead charter, waiting for the project owner.

    Never part of any instructions: accepting one copies its text onto the role
    (or the Lead's charter) and deletes the row; dismissing just deletes it.
    """

    __tablename__ = "project_identity_proposals"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # A role's id, or "orchestrator" for the Lead's charter.
    identity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instructions: Mapped[str] = mapped_column(
        EnvelopedText(16383, max_text_bytes=PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(EnvelopedText(8191), nullable=False)
    # SHA-256 of the text it replaces, so a stale proposal can't overwrite newer text.
    base_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_by_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    ticket_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_project_identity_proposals_created",
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
    )


class SqlProjectOwnershipTransfer(OmnigentBase):
    """An owner's offer to hand a project to one of its members, kept as its history.

    At most one offer per project is open at a time; the store enforces that
    with the project row locked. Accepting moves ``projects.user_id`` in the same
    transaction that marks the row accepted. Resolved rows stay as the record of
    who handed the project to whom, and when.
    """

    __tablename__ = "project_ownership_transfers"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    from_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    to_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # "manager" keeps the old owner as a Manager; "leave" removes them.
    old_owner_role: Mapped[str] = mapped_column(String(16), nullable=False)
    keep_old_owner_approver: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    # offered, accepted, declined, withdrawn or expired.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # What the handover moved and paused, written on acceptance.
    summary: Mapped[dict[str, Any] | None] = mapped_column(EnvelopedJSON(8191), nullable=True)

    # "Offers waiting for me", for the recipient's Inbox and banner.
    __table_args__ = (
        Index(
            "ix_project_ownership_transfers_recipient",
            "workspace_id",
            "to_user_id",
            "status",
        ),
    )


class SqlProjectSlackBinding(OmnigentBase):
    """A project's link to one Slack channel, watched by an automation the owner runs.

    Unique on both ends (Slack channel IDs are unique across workspaces, and a
    shared channel keeps one ID): a channel belongs to at most one project and a project
    to at most one channel, so claiming is a single insert the database arbitrates.
    Disabling keeps the row (and the claim); unlinking deletes it.
    """

    __tablename__ = "project_slack_bindings"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    # Filled in by the watcher's first run when the link didn't carry it.
    slack_team_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    channel_id: Mapped[str] = mapped_column(String(32), nullable=False)
    channel_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # claimed | active | disabled | error | needs_reconnect
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    # Where the watcher automation runs: {"host", "org", "repo", "model"}.
    destination: Mapped[dict[str, Any] | None] = mapped_column(EnvelopedJSON(4096), nullable=True)
    automation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # SHA-256 of the per-binding relay key; the key itself is never stored.
    relay_key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Newest Slack ts the watcher has fully read; advanced only after acceptance.
    channel_cursor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    thread_sync_cursor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_by_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint("workspace_id", "channel_id", name="uq_project_slack_bindings_channel"),
        UniqueConstraint("workspace_id", "project_id", name="uq_project_slack_bindings_project"),
    )


class SqlProjectSlackThread(OmnigentBase):
    """A Slack thread a project is talking in, and the request it is answering."""

    __tablename__ = "project_slack_threads"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    binding_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    thread_ts: Mapped[str] = mapped_column(String(32), primary_key=True)
    root_user: Mapped[str] = mapped_column(String(32), nullable=False)
    # The newest human message the Lead was handed, and the one its root author
    # was last mentioned for, so each new request pings them once.
    request_ts: Mapped[str] = mapped_column(String(32), nullable=False)
    mentioned_request_ts: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_seen_ts: Mapped[str] = mapped_column(String(32), nullable=False)
    ticket_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    worker_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectSlackMessage(OmnigentBase):
    """A Slack message already handled for a link; replays are skipped."""

    __tablename__ = "project_slack_messages"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    binding_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    message_ts: Mapped[str] = mapped_column(String(32), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectSlackOutbox(OmnigentBase):
    """A reply waiting for the watcher to post it in its Slack thread."""

    __tablename__ = "project_slack_outbox"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    binding_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    thread_ts: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # pending | claimed | uncertain | posted | failed
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    slack_ts: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_project_slack_outbox_binding_state", "workspace_id", "binding_id", "state"),
    )


class SqlProjectSlackAudit(OmnigentBase):
    """One audited Slack-link event: who changed a binding, or what the relay did."""

    __tablename__ = "project_slack_audit"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    binding_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(EnvelopedJSON(4096), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_project_slack_audit_project", "workspace_id", "project_id", "created_at"),
    )


class SqlUsageEvent(OmnigentBase):
    """One product-usage event for project telemetry: names and IDs only, never content.

    Kept in the server's own database and pruned after a retention period; nothing
    here is sent anywhere else.
    """

    __tablename__ = "usage_events"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # An enumerated event name, e.g. "message.sent".
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # The person, or NULL for an agent; single-user mode stores "local".
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # An enumerated client or entry point, e.g. "web" or "slack".
    surface: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The ticket, session or role the event is about.
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Small enumerated properties, e.g. which role fields changed; never their values.
    props: Mapped[dict[str, Any] | None] = mapped_column(EnvelopedJSON(2048), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index("ix_usage_events_project_time", "workspace_id", "project_id", "created_at"),
        Index("ix_usage_events_user_time", "workspace_id", "user_id", "created_at"),
        Index("ix_usage_events_time", "workspace_id", "created_at"),
    )


class SqlProjectTicketStageMove(OmnigentBase):
    """One ticket stage move, with the member it counts for, for status metrics.

    A projection of the ticket's created and stage-change events, so metrics read
    an indexed table instead of decoding event payloads and resolving each mover's
    session per request. Built for a project on its first read, then kept current
    as events are written.
    """

    __tablename__ = "project_ticket_stage_moves"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # The event's position on its ticket.
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    moved_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stage_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Whether the stage was a completed one when the ticket moved there.
    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The ticket's creation, not a move.
    is_creation: Mapped[bool] = mapped_column(Boolean, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Who the move counts for, e.g. "user:a@example.com" or "identity:orchestrator".
    member_key: Mapped[str] = mapped_column(String(160), nullable=False)

    __table_args__ = (
        Index("ix_project_ticket_stage_moves_time", "workspace_id", "project_id", "moved_at"),
    )


class SqlProjectTicketStageMoveBuild(OmnigentBase):
    """Marks a project whose stage moves have been built from its events."""

    __tablename__ = "project_ticket_stage_move_builds"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    built_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlProjectTicketLink(OmnigentBase):
    """An untyped, undirected link stored once with the smaller ticket ID first."""

    __tablename__ = "project_ticket_links"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    related_ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_project_ticket_links_reverse",
            "workspace_id",
            "project_id",
            "related_ticket_id",
            "ticket_id",
        ),
    )


class SqlConversation(ConversationBase):
    """
    SQLAlchemy model for the ``conversations`` table.

    Agent Platform (AP) fields for a conversation: identity, timestamps,
    title, hierarchy, the next_position allocator, and the agent binding
    (``agent_id`` + the ``session_overrides`` JSON blob). Omnigent
    operational state lives in :class:`SqlConversationMetadata`.

    :param id: Unique conversation identifier, e.g.
        ``"conv_e4f5a6b7..."``.
    :param created_at: Unix epoch seconds when the conversation was
        created.
    :param updated_at: Unix epoch seconds when the conversation was
        last updated (item append, title change, etc.).
    :param title: Human-readable title; empty string when untitled.
    :param parent_conversation_id: For Phase 4 named sub-agents,
        points at the parent conversation. ``None`` for top-level
        conversations.
    :param root_conversation_id: Id of the root (top-level)
        conversation in the spawn tree. Equal to ``id`` for
        top-level conversations.
    :param next_position: Monotonic allocator for the next item position.
    :param agent_id: Agent bound to the conversation at creation time.
        ``None`` for conversations created without an agent binding.
    :param session_overrides: Compact JSON blob of per-session config
        overrides (reasoning_effort, model_override,
        cost_control_mode_override, harness_override). ``None`` when the
        session uses all agent/spec defaults.
    """

    __tablename__ = "conversations"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(768), nullable=False, server_default="")
    parent_conversation_id: Mapped[str | None] = mapped_column(
        Uuid16(),
        nullable=True,
    )
    root_conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        nullable=False,
    )
    # Monotonic allocator for the next item position in this conversation.
    next_position: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # Agent bound to this conversation at creation time. NULL for conversations
    # created without an agent binding. Indexed for the agent→conversation
    # reverse lookup and the list filters (agent_id / has_agent_id / agent_name).
    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Per-session config overrides packed as a compact JSON object, e.g.
    # ``{"model_override":"claude-opus-4-8","reasoning_effort":"high"}``. Keys:
    # reasoning_effort, model_override, cost_control_mode_override,
    # harness_override. NULL when the session uses all agent/spec defaults; only
    # set keys are stored. Never filtered in SQL — read and written whole with
    # the row (see the store's _encode/_decode_session_overrides).
    session_overrides: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Whether the session is archived (hidden from the default sidebar). Lives
    # here on the AP table so list_conversations can filter it inline alongside
    # the created_at/updated_at sort keys, instead of pre-fetching ids from the
    # Omnigent metadata DB.
    archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    __table_args__ = (
        # Keep created_at unindexed here: ACL-selective listings may rationally
        # use a semi-join plus sort, while an ordering index can encourage many
        # permission probes. The default sidebar (archived=false, updated_at
        # DESC) is served by the archived_updated index below.
        Index("ix_conversations_archived_updated", "workspace_id", "archived", "updated_at", "id"),
        Index(
            "ix_conversations_root_conversation_id",
            "workspace_id",
            "root_conversation_id",
            "id",
        ),
        # Agent→conversation reverse lookup and the agent_id / has_agent_id /
        # agent_name list filters. id trails to complete the PK (index-only).
        Index(
            "ix_conversations_agent_id",
            "workspace_id",
            "agent_id",
            "id",
        ),
        # Child-session listing, and the per-parent title lookup that backs the
        # application-level (parent, title) uniqueness check in create_conversation
        # (no DB unique constraint: the check seeks this parent's children here and
        # filters title as a residual).
        Index(
            "idx_conversations_parent",
            "workspace_id",
            "parent_conversation_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        # Session title search uses lower(title) LIKE '%query%'. Alembic owns
        # the PostgreSQL index because its migration first enables pg_trgm;
        # CRDB bootstrap creates its index directly from model metadata.
        Index(
            "ix_conversations_title_trgm",
            func.lower(title).label("title_lower"),
            postgresql_using="gin",
            postgresql_ops={"title_lower": "gin_trgm_ops"},
        ).ddl_if(dialect="cockroachdb"),
    )


class SqlConversationItem(ConversationBase):
    """
    SQLAlchemy model for the ``conversation_items`` table.

    Each row represents a single item (message, function call,
    function call output, or reasoning block) within a conversation.

    :param id: Unique item identifier with a type-based prefix,
        e.g. ``"msg_a1b2c3..."``, ``"fc_d4e5f6..."``.
    :param conversation_id: Foreign key to
        :class:`SqlConversation.id`. Cascades on delete.
    :param response_id: The task/response ID this item belongs to,
        e.g. ``"resp_d8e9f0a1..."``.
    :param created_at: Unix epoch seconds when the item was created.
    :param status: Item status string. Defaults to ``"completed"``.
    :param position: Zero-based ordering index within the
        conversation. Used for deterministic item ordering.
    :param type: Item type discriminator, one of ``"message"``,
        ``"function_call"``, ``"function_call_output"``,
        ``"reasoning"``.
    :param data: JSON-serialized item payload. Structure varies by
        ``type``.
    :param search_text: Plain-text extraction of ``data`` used for
        full-text search indexing.
    :param created_by: Identity of the human actor who authored the
        item, or ``None`` for agent/tool/system items and single-user
        mode. Mirrors :class:`SqlComment.created_by`.
    """

    __tablename__ = "conversation_items"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # conversation_id leads id in the PK so a conversation's items stay
    # contiguous for the per-conversation prefix scans that dominate reads.
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    response_id: Mapped[str] = mapped_column(String(64))
    # In the PK so deployments can PARTITION BY (created_at) with pure DDL —
    # both PostgreSQL and MySQL require the partition key in the PK and in
    # every unique index. Immutable: items are insert/delete-only.
    created_at: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ITEM_STATUS: completed=1). Only "completed" is written today, but the
    # CHECK admits the wider OpenAI-style status vocabulary reserved there.
    status: Mapped[int] = mapped_column(SmallInteger, default=1)
    position: Mapped[int] = mapped_column(Integer)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ITEM_TYPE). The store converts to/from the string name at the
    # row↔entity boundary.
    type: Mapped[int] = mapped_column(SmallInteger)
    data: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        # Backs the per-conversation position-ordered scan (the dominant read).
        # Non-unique on purpose: the real position allocator is the next_position
        # counter advanced under _lock_conversation, which never reuses a
        # position; the DB is not relied on to enforce it (nothing catches a
        # collision). Being non-unique also means it needs no partition key, so
        # created_at is left out — the PK still carries it for partition-readiness.
        Index(
            "ix_conversation_items_conversation_id_position",
            "workspace_id",
            "conversation_id",
            "position",
        ),
        # Fork-truncation looks up by workspace_id + conversation_id +
        # response_id; id trails to complete the PK.
        Index(
            "ix_conversation_items_response_id",
            "workspace_id",
            "conversation_id",
            "response_id",
            "id",
        ),
        # Latest-message previews scan one type per conversation ordered by
        # position DESC (list_latest_message_items_for_conversations). Ordering
        # type before position lets the scan seek to (workspace_id,
        # conversation_id, type) and walk position DESC directly, avoiding a
        # heap recheck on type — which no other index covers.
        Index(
            "ix_conversation_items_conv_type_position",
            "workspace_id",
            "conversation_id",
            "type",
            text("position DESC"),
        ),
        CheckConstraint(
            "type IN (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)",
            name="ck_conversation_items_type",
        ),
        CheckConstraint("status IN (1, 2, 3, 4)", name="ck_conversation_items_status"),
    )


# Width of the ``conversation_labels.value`` column. Exported so the store
# (and the session-status error-label path) can clamp values to fit instead
# of letting an over-length write raise ``DataError`` on PostgreSQL.
LABEL_VALUE_MAX_LEN = 256


class SqlConversationLabel(ConversationBase):
    """
    SQLAlchemy model for the ``conversation_labels`` table.

    One row per (conversation, label-key) pair. Labels live in
    a dedicated table rather than a JSON column on
    ``conversations`` so per-key UPDATEs are atomic without
    read-modify-write (see POLICIES.md §6). The table is keyed
    only by ``conversation_id`` + ``key``, so it is untouched
    by compaction (which rewrites ``conversation_items``) —
    labels set turn 3 still exist turn 20 even after the
    earlier turns have been folded into a summary.

    :param conversation_id: The conversation this label belongs
        to. Composite PK member. Deleted with the conversation
        via ``ON DELETE CASCADE``.
    :param key: The label key, e.g. ``"integrity"``,
        ``"sensitivity"``. Composite PK member.
    :param value: The label value as a string, e.g. ``"0"``,
        ``"confidential"``. All label values are string-typed
        regardless of what the YAML author wrote — the parser
        coerces scalar / list values during spec load
        (POLICIES.md §14).
    :param updated_at: Unix epoch seconds of the last write.
        Single timestamp for each row; on UPSERT the row's
        timestamp is refreshed even when the value is
        unchanged (matches omnigent parity and keeps
        debugging timelines accurate).
    """

    __tablename__ = "conversation_labels"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(String(LABEL_VALUE_MAX_LEN))
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlComment(OmnigentBase):
    """SQLAlchemy model for the ``comments`` table.

    Stores per-review comments associated with a conversation.
    Each comment is anchored to a character range in the file expressed
    as absolute document-level offsets. Comments survive server restarts
    and are cleaned up when the owning conversation is deleted.

    :param id: UUID primary key, e.g. ``"a1b2c3d4-..."``.
    :param conversation_id: The conversation this comment belongs to.
    :param path: File path relative to the workspace root,
        e.g. ``"src/App.tsx"``.
    :param start_index: 0-based absolute character offset (inclusive)
        within the file where the anchor range begins.
    :param end_index: 0-based absolute character offset (exclusive)
        within the file where the anchor range ends.
    :param body: The comment text.
    :param status: One of ``"draft"``, ``"addressed"``.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch **microseconds** of the last
        body/status mutation; set at creation for never-edited
        comments. Feeds the per-session comments fingerprint surfaced
        on ``GET /v1/sessions`` so clients can detect comment changes;
        microsecond precision keeps back-to-back mutations within one
        second distinguishable while remaining an exact integer in
        JavaScript. ``BigInteger`` because epoch-µs overflows a
        32-bit column on PostgreSQL.
    :param anchor_content: Plain-text snapshot of the selected range at
        comment creation time. Used to re-anchor the comment (e.g. via
        content search) when the file is subsequently edited.
        ``NULL`` for legacy comments created before anchor support.
    :param created_by: Email of the user who created this comment,
        e.g. ``"alice@example.com"``. ``NULL`` for legacy comments or
        comments created in single-user mode.
    :param anchor_metadata: Bounded provider-specific coordinates for comments
        that are not anchored by workspace-file character offsets.
    """

    __tablename__ = "comments"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # conversation_id leads id in the PK so a conversation's comments stay
    # contiguous for the per-conversation prefix scans that dominate reads
    # (list_for_conversation, fingerprints, cascade delete). This subsumes the
    # old ix_comments_conversation_id secondary index; list_for_conversation's
    # ORDER BY created_at now filesorts the (small) per-conversation row set.
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    path: Mapped[str] = mapped_column(String(4096))
    start_index: Mapped[int] = mapped_column(Integer)
    end_index: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(CompressedText)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # COMMENT_STATUS: draft=1, addressed=2).
    status: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    anchor_content: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    anchor_metadata: Mapped[str | None] = mapped_column(
        CompressedText(max_stored_bytes=COMMENT_ANCHOR_MAX_STORED_BYTES), nullable=True
    )

    __table_args__ = (CheckConstraint("status IN (1, 2)", name="ck_comments_status"),)


def policy_name_cksum(name: str) -> bytes:
    """Return the sha256 digest of a policy name.

    This 32-byte digest is what the name-uniqueness indexes key on instead
    of the raw ``VARCHAR(256)`` name — a fixed, compact index entry. Two
    names collide iff their digests do, so uniqueness is preserved.
    """
    return hashlib.sha256(name.encode("utf-8")).digest()


def _default_policy_name_cksum(context: Any) -> bytes:
    """Column default: derive ``name_cksum`` from the bound ``name`` on INSERT.

    Mirrors the ``workspace_id`` default pattern so every ORM insert stamps
    the checksum without the caller setting it. Column defaults do not fire
    on UPDATE, so renames recompute it explicitly in the store.
    """
    return policy_name_cksum(context.get_current_parameters()["name"])


class SqlPolicy(OmnigentBase):
    """
    SQLAlchemy model for the ``policies`` table.

    Policies are either session-scoped (``session_id`` set, FK to
    ``conversations.id``) or server-wide defaults
    (``session_id IS NULL``).

    Session-scoped policies are created via
    ``POST /v1/sessions/{session_id}/policies``. Default policies
    are created via ``POST /v1/policies``.

    :param id: Opaque PK, e.g. ``"pol_a1b2c3..."``.
    :param name: Human-readable name. UNIQUE per session for
        session policies; globally unique for default policies
        (``session_id IS NULL``). Uniqueness is enforced in the
        store (application layer), not by a DB constraint, and
        keys on ``name_cksum`` rather than this column.
    :param name_cksum: sha256 digest of ``name`` (32 bytes). The
        store's name-uniqueness checks key on this compact digest
        instead of the wide ``VARCHAR(256)`` name, backed by
        ``ix_policies_name_cksum``. Stamped on INSERT by a column
        default; recomputed by the store on rename.
    :param session_id: FK to ``conversations.id``. ``None`` for
        server-wide default policies. ``ON DELETE CASCADE`` so
        removing a session cleans up its policies.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write,
        ``None`` if the row has never been updated.
    :param type: Handler discriminator: ``"python"``,
        ``"url"``.
    :param handler: Dotted import path (``type="python"``)
        or HTTPS URL (``type="url"``).
    :param factory_params: JSON-encoded dict of kwargs passed to
        the handler when it is a factory function. ``None`` when
        the handler is a direct callable or for ``type="url"``.
    :param enabled: Whether the engine consults this row.
        Defaults to true.
    :param scope: ``"default"`` for server-wide policies;
        ``"session"`` for session-scoped policies. Explicit
        discriminator so queries filter by column value instead
        of checking ``session_id IS NULL``.
    :param created_by: User ID of the admin who created this
        policy. ``None`` in single-user mode or for
        session-scoped policies.
    """

    __tablename__ = "policies"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    # sha256(name) — the value the name-uniqueness indexes key on instead of
    # the wide name column. Stamped from `name` on INSERT via the column
    # default; the store recomputes it on rename (defaults don't fire on UPDATE).
    name_cksum: Mapped[bytes] = mapped_column(_CKSUM32, default=_default_policy_name_cksum)
    # Nullable: NULL for server-wide default policies.
    session_id: Mapped[str | None] = mapped_column(
        Uuid16(),
        nullable=True,
    )
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Handler discriminator stored as a stable int code (see
    # omnigent.db.enum_codecs POLICY_TYPE: python=1, url=2).
    type: Mapped[int] = mapped_column(SmallInteger)
    # Dotted import path (type="python") or HTTPS URL
    # (type="url") for the policy handler. Opaque; never SQL-filtered
    # — stored compressed (CompressedText).
    handler: Mapped[str] = mapped_column(CompressedText)
    # JSON-encoded dict of factory kwargs for type="python" when
    # the handler is a factory function. NULL when the handler is
    # a direct callable or for type="url". See the design doc's
    # FunctionRef.arguments pattern. Opaque; never SQL-filtered
    # — stored compressed (CompressedText).
    factory_params: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    # "default" for server-wide policies; "session" for per-conversation
    # copies. Mirrors the agents.kind pattern so queries filter by column
    # value rather than session_id IS NULL. Enum stored as a stable int
    # code (see omnigent.db.enum_codecs POLICY_SCOPE: default=1, session=2).
    scope: Mapped[int] = mapped_column(SmallInteger)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        CheckConstraint("type IN (1, 2)", name="ck_policies_type"),
        CheckConstraint("scope IN (1, 2)", name="ck_policies_scope"),
        # One index serves both listing paths. scope leads (the global-vs-
        # session discriminator), then session_id:
        #   - list_defaults:     WHERE workspace_id=? AND scope='default'
        #   - list_for_session:  WHERE workspace_id=? AND scope='session'
        #                              AND session_id=?
        # scope must precede session_id so the defaults query (which does not
        # constrain session_id) can still seek. Both listings sort their small
        # result set by created_at in memory (created_at is deliberately left
        # out — it can't cover both sorts, see migration d4c1b9e6f3a2).
        # Any future session_id lookup must also constrain scope to seek here.
        Index("ix_policies_scope_session", "workspace_id", "scope", "session_id", "id"),
        # Name uniqueness is enforced in the store, not by a DB constraint:
        # default policies must have globally-unique names while session
        # policies must be unique only within their session — a "unique within
        # a subset" rule that can't be a partial unique index (MySQL has none).
        # The store's create/update checks (session) and create_default/
        # update_default (default) key on name_cksum; this plain index backs
        # those lookups.
        Index("ix_policies_name_cksum", "workspace_id", "name_cksum", "id"),
    )


class SqlHost(OmnigentBase):
    """
    SQLAlchemy model for the ``hosts`` table.

    Each row represents a machine that has connected to the server
    via ``omnigent host``. The row is upserted on first connect
    and updated on subsequent reconnects (name, status, timestamps).

    :param host_id: Stable host identifier from the host's local
        ``~/.omnigent/config.yaml``, e.g. ``"host_a1b2c3d4e5f6..."``.
    :param name: Human-readable name from ``config.yaml``, e.g.
        ``"corey-laptop"``. Displayed in the Web UI host picker. Max 64
        characters.
    :param user_id: User ID from the Databricks auth Bearer token
        presented during the host's WebSocket handshake, e.g.
        ``"corey.zumar@databricks.com"``.
    :param status: ``"online"`` when the host has an active WebSocket
        connection, ``"offline"`` when disconnected.
    :param created_at: Unix epoch seconds when the host was first
        registered (first ``omnigent host``).
    :param updated_at: Unix epoch seconds the row was last touched — a
        status change (connect/disconnect) or a tunnel heartbeat. Doubles
        as the host's last-seen for the liveness freshness gate, so a
        host that crashed without a graceful disconnect ages out of the
        "online" set once this stops advancing.
    :param token_hash: Hex SHA-256 digest of the launch token that
        authenticates a SERVER-MANAGED sandbox host's tunnel connection
        (``host_type="managed"`` sessions) — never the raw token.
        ``NULL`` for external (user-connected) hosts. Overwritten when
        the sandbox is relaunched, which atomically revokes the
        previous generation's token.
    :param token_expires_at: Unix epoch seconds after which the launch
        token no longer authenticates. Scoped to the TOKEN, not the
        host — the host row is durable across sandbox generations; the
        expiry is set past the provider's maximum sandbox lifetime so a
        live sandbox can always reconnect while a token leaked from a
        dead one cannot. ``NULL`` for external hosts.
    :param sandbox_provider: Sandbox provider backing a managed host,
        e.g. ``"modal"``. ``NULL`` for external hosts — non-NULL is the
        "this host is server-managed" discriminator.
    :param sandbox_id: Provider-assigned id of the sandbox currently
        backing the host, e.g. ``"sb-a1b2c3"`` — what termination is
        issued against. ``NULL`` for external hosts.
    :param terminating_sandbox_id: Provider-assigned id detached from the
        active host generation and awaiting successful provider termination.
        A fresh generation may be registered in ``sandbox_id`` while this
        cleanup remains pending.
    :param deleted_at: Logical deletion timestamp for a managed host whose
        provider sandbox cleanup is still pending. The row is physically
        removed after every recorded sandbox id terminates successfully.
    :param configured_harnesses: JSON-encoded per-harness readiness map
        reported in the host's last ``host.hello`` frame, e.g.
        ``'{"claude-sdk": true, "codex": false}'``. ``NULL`` when the
        host has never reported it (older host build) — unknown, not
        "nothing configured". Surfaced via ``GET /v1/hosts`` so the web
        agent picker can warn about unconfigured harnesses.
    """

    __tablename__ = "hosts"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    host_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Session-owner identity from the Databricks auth Bearer token. String(128)
    # matches session_permissions.user_id and every other user-identity column
    # in this schema.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # HOST_STATUS: online=1, offline=2).
    status: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
    token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_expires_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sandbox_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sandbox_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    terminating_sandbox_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Opaque; never SQL-filtered — stored compressed (CompressedText).
    configured_harnesses: Mapped[str | None] = mapped_column(CompressedText, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (1, 2)",
            name="ck_hosts_status",
        ),
        # (workspace_id, user_id, name) was the old PK; keep it unique so the
        # upsert-on-connect logic (look up by user_id+name to detect host_id
        # rotation) stays consistent.
        UniqueConstraint(
            "workspace_id", "user_id", "name", name="uq_hosts_workspace_user_id_name"
        ),
        Index("ix_hosts_sandbox_scan", "sandbox_id", "workspace_id", "host_id"),
        Index(
            "ix_hosts_terminating_sandbox_scan",
            "terminating_sandbox_id",
            "workspace_id",
            "host_id",
        ),
    )


class SqlUserDailyCost(OmnigentBase):
    """
    SQLAlchemy model for the ``user_daily_cost`` table.

    A running per-user, per-UTC-day rollup of LLM spend, used by
    cost-aware policies (e.g. the "downgrade expensive model once a
    user has spent >$X today" sample policy) to read a user's
    accumulated daily cost as a single O(1) point lookup instead of
    aggregating the per-session ``conversations.session_usage`` blobs
    on every policy evaluation.

    One row per ``(workspace_id, user_id, day_utc)``. Incremented (UPSERT
    ``cost_usd = cost_usd + delta``) at each turn boundary from the
    cost write sites — but only when the session runs under at least
    one policy, so the table is never touched in deployments that
    have no policies configured (this keeps the shared server code
    inert against a database that lacks this table).

    :param user_id: The user the cost is attributed to — the session
        creator (``LEVEL_OWNER`` grantee), e.g.
        ``"alice@example.com"``.
    :param day_utc: The UTC calendar day the spend occurred, as an
        ISO date string ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        Bucketed by the turn's wall-clock time, so a session spanning
        midnight splits its cost across both days correctly.
    :param cost_usd: Cumulative USD spend for this user on this day.
        Starts at the first turn's delta and grows by each subsequent
        turn's delta.
    :param ask_approved_usd: Highest soft warning checkpoint (USD) the
        user has already approved continuing past for this day — read
        and written by the per-user daily cost-budget policy so an
        approved checkpoint prompts at most once per day (across all of
        the user's sessions), not once per session. ``0.0`` (the
        server default) means no checkpoint approved yet.
    :param updated_at: Unix epoch seconds of the last increment.
    """

    __tablename__ = "user_daily_cost"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    day_utc: Mapped[str] = mapped_column(String(10), primary_key=True)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False)
    ask_approved_usd: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlSessionDailyCost(OmnigentBase):
    """
    SQLAlchemy model for the ``session_daily_cost`` table.

    A per-session, per-UTC-day rollup of LLM spend, written beside
    ``user_daily_cost`` at each priced turn. Lets a project sum the spend
    that happened within a window (e.g. the trailing 7 days) across its
    sessions instead of their lifetime totals.

    :param conversation_id: The session (or sub-agent) that incurred the cost.
    :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
    :param cost_usd: USD spend for this session on this day.
    :param updated_at: Unix epoch seconds of the last increment.
    """

    __tablename__ = "session_daily_cost"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    conversation_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    day_utc: Mapped[str] = mapped_column(String(10), primary_key=True)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlProjectDailyCost(OmnigentBase):
    """
    SQLAlchemy model for the ``project_daily_cost`` table.

    A per-project rollup of ``session_daily_cost``: each row is one root
    session's spend on one UTC day, counted for a project the session or its
    root is filed in. The project Summary reads a window as a primary-key
    range scan instead of joining every session's rows.

    :param project_id: The project the spend counts for.
    :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
    :param root_id: The root session whose family incurred it.
    :param cost_micros: Spend in integer micro-dollars: the sum of each
        session-day's ``cost_usd`` rounded to micros, so totals match the
        per-session rows exactly.
    :param updated_at: Unix epoch seconds of the last change.
    """

    __tablename__ = "project_daily_cost"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    day_utc: Mapped[str] = mapped_column(String(10), primary_key=True)
    root_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    cost_micros: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlScheduledTask(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_tasks`` table.

    A scheduled task is a saved, scheduled instruction that fires an agent
    session on a recurring schedule (``rrule``).

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param name: Human-readable task name, e.g. ``"nightly triage"``.
    :param prompt: The instruction dispatched to the agent on each firing.
    :param rrule: The required RFC 5545 recurrence rule for the recurring
        trigger, e.g. ``"FREQ=DAILY;BYHOUR=9;BYMINUTE=0"``. Evaluated in
        ``timezone``.
    :param user_id: User the spawned session's ``LEVEL_OWNER`` grant is
        written for — who the run belongs to, e.g. ``"alice@example.com"``.
        ``None`` in single-user / OSS mode; the fire path resolves it to the
        reserved ``"local"`` user.
    :param agent_id: The agent bound to this task (relates to
        ``agents.id``). Cascade cleanup on agent deletion is application-owned
        — there is no DB-level foreign key (schema Rule R032).
    :param model_override: Per-task LLM model override, e.g.
        ``"claude-opus-4-7"``. ``None`` means use the agent default.
    :param reasoning_effort: Per-task reasoning-effort hint, e.g. ``"high"``.
        ``None`` means use the agent default.
    :param permission_mode: Per-task permission mode for native coding harnesses
        that support one (Claude Code), e.g. ``"acceptEdits"``. The fire path
        turns it into the runner's ``--permission-mode`` launch arg. ``None``
        means use the agent default.
    :param workspace: Absolute path on disk where a fired session's runner
        should start (the source repo / working dir). ``None`` when unset.
    :param base_branch: Git base ref a firing branches FROM when it creates a
        worktree at fire time (mirrors session-create's ``git.base_branch``
        input). Pairs with ``workspace``:
        ``workspace`` is where, ``base_branch`` is what to branch from. ``None``
        when unset. The per-run *output* branch is not stored on the definition.
    :param execution_target: Where a firing runs —
        ``connected_host``/``managed_sandbox``. ``connected_host`` resolves the
        owner's live host at fire time (see ``host_id``); ``managed_sandbox``
        provisions/adopts a sandbox at fire time. Stored as a stable int code
        (see omnigent.db.enum_codecs SCHEDULED_TASK_EXECUTION_TARGET); the store
        converts to/from the string name at the row↔entity boundary. Defaults to
        ``connected_host``.
    :param host_id: For ``execution_target=connected_host``, the specific host
        to run on (relates to ``hosts.host_id``; no DB foreign key, Rule R032).
        ``None`` means "the owner's freshest online host". Always ``None`` for
        ``managed_sandbox`` (the sandbox is provisioned/adopted under a
        deterministic id at fire time, so there is nothing to pin).
    :param timezone: IANA timezone the trigger is evaluated in, e.g.
        ``"America/Los_Angeles"``.
    :param state: Lifecycle state — ``active``/``paused``/``deleted``/``completed``.
        The scheduler only dispatches ``active`` tasks; ``completed`` schedules
        have no remaining occurrences.
        Stored as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_STATE); the store converts to/from the string name at the
        row↔entity boundary. Defaults to ``active``.
    :param last_run_at: Unix epoch seconds of the most recent firing, or
        ``None`` if it has never fired.
    :param last_run_conversation_id: The conversation created by the most recent
        firing (relates to ``conversations.id``). ``None`` if never fired or the
        referenced conversation was deleted (application-owned SET-NULL cleanup;
        no DB foreign key).
    :param session_mode: Which session each firing uses — ``new`` (a new session
        per firing) or ``continue`` (one session, ``session_id``, across
        firings). Stored as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_SESSION_MODE). Defaults to ``new``.
    :param session_id: For ``session_mode=continue``, the session firings
        continue (relates to ``conversations.id``; no DB foreign key, Rule R032).
        ``None`` until the first such firing creates it, unless a session was
        chosen.
    :param workflow_id: The saved workflow every run starts as a run of (relates
        to ``workflows.id``; no DB foreign key, Rule R032). ``None`` for a task
        that runs no saved workflow.
    :param kind: What the task is for — ``automation`` (1, the default),
        ``reminder`` (2), a one-time message an agent set for its own session, or
        ``timer`` (3), a hidden one-shot or repeating wake an agent set with
        ``sys_timer_set``. Clients list only automations; timers also have their
        own schedule arithmetic and delivery.
    :param smart_routing: Whether the task's runs use Smart Routing instead of
        a fixed model: on (1) or off (2). ``None`` until the owner chooses.
    :param notifications: Whether the sessions the task's runs start notify its
        owner; ``False`` starts them muted. Defaults to ``True``.
    :param max_retries: How many times a run whose startup failed is started
        again. Defaults to ``0``, which never retries.
    :param overlap_mode: What a due occurrence does while the task's previous
        run is still going: start anyway (1, the default), be skipped (2) or
        wait in a queue (3).
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if the
        row has never been updated.
    """

    __tablename__ = "scheduled_tasks"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    next_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    project_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # Opaque grant reference, never credentials.
    delegation_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16, primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Opaque free text, never SQL-queried — stored compressed (CompressedText).
    prompt: Mapped[str] = mapped_column(CompressedText, nullable=False)
    # RFC 5545 recurrence rule, e.g. "FREQ=DAILY;BYHOUR=9;BYMINUTE=0".
    rrule: Mapped[str] = mapped_column(String(512), nullable=False)
    # Session-owner identity: the spawned run's LEVEL_OWNER grant is written
    # for this user. Nullable — None in single-user/OSS mode (the fire path
    # resolves null to the reserved "local" user). String(128) to match
    # session_permissions.user_id (the column the LEVEL_OWNER grant is
    # written into) and every other user-identity column in this schema.
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Relates to agents.id. No DB foreign key (Rule R032); cascade is app-owned.
    agent_id: Mapped[str] = mapped_column(Uuid16, nullable=False)
    # Per-task overrides — None means fall back to the agent default. Widths
    # mirror the matching conversations.* override columns.
    model_override: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Per-task permission mode for native coding harnesses that carry one
    # (Claude Code). The fire path converts it to the runner's
    # ``--permission-mode`` launch arg. NULL = use the agent default.
    permission_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # JSON list of MCP service names every fired session starts with. NULL = none.
    mcp_services: Mapped[str | None] = mapped_column(String(4096), nullable=True)
    # Per-firing cost budget in USD. When set, the fire path attaches a
    # cost_budget policy to each spawned session. NULL = no per-firing cap.
    max_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    workspace: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Git base ref a firing branches from when it creates a worktree at fire
    # time (mirrors session-create's git.base_branch input). None when unset.
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Where a firing runs, as a stable int code (see omnigent.db.enum_codecs
    # SCHEDULED_TASK_EXECUTION_TARGET: connected_host=1, managed_sandbox=2).
    # connected_host → resolve the owner's live host at fire time (see host_id);
    # managed_sandbox → provision/adopt a sandbox at fire time. Defaults to
    # connected_host so existing rows keep connected-host behavior. The store
    # converts to/from the string name at the row↔entity boundary.
    execution_target: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # For execution_target=connected_host: the specific host to run on (relates
    # to hosts.host_id; No DB foreign key, Rule R032). None = "the owner's
    # freshest online host, whichever". Always None for managed_sandbox (the
    # sandbox is provisioned/adopted under a deterministic id at fire time, so
    # there is nothing to pin here).
    host_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="UTC")
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # SCHEDULED_TASK_STATE: active=1, paused=2, deleted=3, completed=4). The
    # store converts to/from the string name at the row↔entity boundary.
    state: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    last_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Relates to conversations.id. No DB foreign key (Rule R032); the
    # application nulls this out when the referenced conversation is deleted.
    last_run_conversation_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # Stable int code (see omnigent.db.enum_codecs SCHEDULED_TASK_SESSION_MODE:
    # new=1, continue=2). Defaults to new so existing tasks keep a new session
    # per firing.
    session_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # Relates to conversations.id. No DB foreign key (Rule R032).
    session_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # The session each run's new session starts as a copy of. Relates to
    # conversations.id. No DB foreign key (Rule R032).
    source_session_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # The saved workflow every run starts as a run of. Relates to workflows.id.
    # No DB foreign key (Rule R032).
    workflow_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # The project role each run takes the persona of, in a fresh side chat of the
    # role's current session. Relates to project_identities.id. No DB foreign key.
    project_identity_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # How long after a firing missed while the pinned host was offline the task
    # still runs it once, when the host is back. NULL = a missed firing stays missed.
    catch_up_window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Stable int code: automation=1, reminder=2, timer=3. Defaults to automation so
    # existing tasks keep listing as automations.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # Stable int code: on=1, off=2. NULL keeps "never chosen" apart from off.
    smart_routing: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # False starts run sessions muted for the task's owner.
    notifications: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    # Defaults keep existing tasks, and servers that omit these, on today's behavior.
    max_retries: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    # Stable int code: allow=1, skip=2, queue=3.
    overlap_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("state IN (1, 2, 3, 4)", name="ck_scheduled_tasks_lifecycle_state"),
        CheckConstraint("execution_target IN (1, 2)", name="ck_scheduled_tasks_execution_target"),
        CheckConstraint("session_mode IN (1, 2)", name="ck_scheduled_tasks_session_mode"),
        CheckConstraint("kind IN (1, 2, 3)", name="ck_scheduled_tasks_task_kind"),
        CheckConstraint("smart_routing IN (1, 2)", name="ck_scheduled_tasks_smart_routing"),
        CheckConstraint("overlap_mode IN (1, 2, 3)", name="ck_scheduled_tasks_overlap_mode"),
        # SQLite stores any value in a SMALLINT column, so it could hold a long string.
        CheckConstraint(
            "typeof(max_retries) = 'integer'", name="ck_scheduled_tasks_max_retries_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        Index("ix_scheduled_tasks_due", "state", "next_run_at", "workspace_id", "id"),
        # Covers a user's task listing ordered by creation time.
        Index(
            "ix_scheduled_tasks_user_scope",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
        # Lists one kind of a user's tasks without reading other kinds' rows, and finds
        # any task of a kind in one lookup, as the timer-kind downgrade does.
        Index(
            "ix_scheduled_tasks_kind_scope",
            "kind",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
        # Pages one agent's tasks across owners, e.g. every proactive-agent task.
        Index("ix_scheduled_tasks_agent", "workspace_id", "agent_id", "id"),
        # Finds the tasks that catch up missed runs.
        Index("ix_scheduled_tasks_catch_up", "catch_up_window_seconds", "workspace_id", "id"),
    )


class SqlScheduledTaskRun(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_task_runs`` table.

    One row per firing of a scheduled task — the run history. Recorded and
    advanced by the scheduler as a firing moves through its lifecycle.

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param scheduled_task_id: The task this run belongs to (relates to
        ``scheduled_tasks.id``; also a :class:`Uuid16`). Indexed for per-task
        history listing. Cascade cleanup on task deletion is application-owned —
        no DB foreign key (Rule R032).
    :param conversation_id: The conversation created by this firing (relates to
        ``conversations.id``). ``None`` before dispatch, or after the referenced
        conversation is deleted (application-owned SET-NULL; no DB foreign key).
    :param status: Lifecycle state —
        ``scheduled``/``starting``/``running``/``succeeded``/``failed``/``skipped``. Stored
        as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_RUN_STATUS); the store converts to/from the string name
        at the row↔entity boundary.
    :param scheduled_at: Unix epoch seconds the firing was scheduled for.
    :param fired_at: Unix epoch seconds dispatch actually began, or ``None`` if
        it has not fired yet.
    :param finished_at: Unix epoch seconds the run reached a terminal state, or
        ``None`` if still pending/running.
    :param error: Failure detail when ``status = 'failed'``; ``None`` otherwise.
    :param error_code: Short failure classification (e.g. ``"timeout"``,
        ``"rate_limited"``) for future retryable-vs-terminal retry logic;
        ``None`` unless ``status = 'failed'``.
    :param trigger_kind: What started the run, as a stable int code: its
        schedule (1), a Run now request (2) or a retry of an earlier run (3).
        It repeats the prefix of ``trigger_key`` as an integer an index can
        seek. ``None`` on a run recorded by a release without this column.
    :param prompt_dispatch: Whether the run's prompt has left the executor that
        claimed it, as a stable int code: not started (1) or started (2).
        ``None`` on a run claimed by a release that doesn't record it, which
        proves nothing either way.
    """

    __tablename__ = "scheduled_task_runs"
    # Canonical occurrence key, without trailing whitespace.
    trigger_key: Mapped[str | None] = mapped_column(
        String(256).with_variant(
            MySQLVarchar(256, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"
        ),
        nullable=True,
    )
    # The occurrence's assigned host, independent of later task edits.
    host_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    lease_expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16, primary_key=True)
    # Relates to scheduled_tasks.id. No DB foreign key (Rule R032); cascade is
    # app-owned.
    scheduled_task_id: Mapped[str] = mapped_column(Uuid16, nullable=False)
    # Relates to conversations.id. No DB foreign key; app nulls on delete.
    conversation_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # SCHEDULED_TASK_RUN_STATUS int code; 6 represents starting.
    status: Mapped[int] = mapped_column(SmallInteger)
    scheduled_at: Mapped[int] = mapped_column(BigInteger)
    fired_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    finished_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Opaque free-text error blob, never SQL-queried — stored compressed.
    error: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    # Short, queryable failure classification token (e.g. "timeout",
    # "rate_limited") for future retry logic. Bounded plain string, not a blob;
    # no CHECK constraint (no code taxonomy defined yet).
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Stable int code: schedule=1, manual=2, retry=3.
    trigger_kind: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Stable int code: not_started=1, started=2.
    prompt_dispatch: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (1, 2, 3, 4, 5, 6)",
            name="ck_scheduled_task_runs_dispatch_status",
        ),
        CheckConstraint("trigger_kind IN (1, 2, 3)", name="ck_scheduled_task_runs_trigger_kind"),
        CheckConstraint(
            "prompt_dispatch IN (1, 2)", name="ck_scheduled_task_runs_prompt_dispatch"
        ),
        UniqueConstraint(
            "workspace_id",
            "scheduled_task_id",
            "trigger_key",
            name="uq_scheduled_task_runs_occurrence",
        ),
        Index(
            "ix_scheduled_task_runs_expired_claims",
            "status",
            "lease_expires_at",
            "workspace_id",
            "id",
        ),
        Index(
            "ix_scheduled_task_runs_scheduled_task_id",
            "workspace_id",
            "scheduled_task_id",
            "scheduled_at",
            "id",
        ),
        # Reverse lookup conversation_id -> run for the event-driven completion
        # hook (get_running_run_by_conversation), which fires on every turn's
        # terminal edge; without this the lookup is a full-table scan.
        # Superseded by ix_scheduled_task_runs_conversation_status; a later
        # migration drops it after an observation period.
        Index(
            "ix_scheduled_task_runs_conversation_id",
            "workspace_id",
            "conversation_id",
        ),
        # The same lookup once a continued session has collected one run per
        # firing: status keeps it to the running run.
        Index(
            "ix_scheduled_task_runs_conversation_status",
            "workspace_id",
            "conversation_id",
            "status",
            "id",
        ),
        # Seeks a task's runs of one status and kind, such as its waiting retry, and
        # the ones of them scheduled after a given time, without reading its history.
        Index(
            "ix_scheduled_task_runs_task_status",
            "workspace_id",
            "scheduled_task_id",
            "status",
            "trigger_kind",
            "scheduled_at",
            "id",
        ),
    )


class SqlSessionJournalEntry(OmnigentBase):
    """
    SQLAlchemy model for the ``session_journal_entries`` table.

    One append-only entry in a session's journal: a plan, a step status, a note,
    or a record of work sent to another session. Entries are never updated and
    are deleted only with their session.

    :param conversation_id: The session that owns the journal (relates to
        ``conversations.id``; no DB foreign key, Rule R032).
    :param position: The entry's place in the session's journal, 0, 1, 2, …,
        allocated from ``session_journal_heads.next_position`` under its lock.
    :param created_at: Unix epoch seconds when the entry was appended. Set once;
        a deployment can partition the table on it.
    :param id: UUID of the entry, stored as 16 raw bytes.
    :param kind: The entry kind as a ``JOURNAL_ENTRY_KIND`` code
        (``omnigent.db.enum_codecs``).
    :param scheduled_task_run_id: The automation run the session was serving
        (relates to ``scheduled_task_runs.id``; no DB foreign key); ``None``
        outside automation runs.
    :param workflow_id: The saved workflow the entry was written under, a UUID
        in the session ID's format: set on the plan that starts a run of it, and
        on the statuses and notes written while that plan is current. ``None``
        outside saved workflows.
    :param step: The plan step the entry is about, e.g. ``"propose"``; ``None``
        for entries about no step, such as plans.
    :param idempotency_key: Names the write that appended the entry, e.g.
        ``"tool:toolu_01…"``, so a retried append returns the existing entry.
    :param content: The kind's fields as the journal store encodes them:
        compressed JSON, or a deployment's encrypted envelope, at most
        :data:`MAX_STORED_VALUE_BYTES` bytes stored.
    """

    __tablename__ = "session_journal_entries"

    # A new table takes no database defaults; writes always name the workspace.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    conversation_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    # In the PK so a deployment can partition by time with pure DDL; no unique
    # key may leave it out. Immutable: entries are insert/delete-only.
    created_at: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    # No CHECK, so adding a kind needs no migration.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    scheduled_task_run_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    workflow_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    step: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # Encoded by the journal store rather than the column type, so a deployment
    # that encrypts content can do a whole page in one call.
    content: Mapped[bytes] = mapped_column(BoundedBinary(MAX_STORED_VALUE_BYTES), nullable=False)

    # Every index is non-unique and ends with the primary key: the heads lock,
    # not the database, keeps positions and idempotency keys unique.
    __table_args__ = (
        # Resolves an entry ID to its position for after/before cursors.
        Index(
            "ix_session_journal_entries_id",
            "workspace_id",
            "conversation_id",
            "id",
            "position",
            "created_at",
        ),
        # Finds an earlier attempt of a retried append.
        Index(
            "ix_session_journal_entries_idempotency_key",
            "workspace_id",
            "conversation_id",
            "idempotency_key",
            "position",
            "created_at",
        ),
        # Pages one kind in order, e.g. the current plan and plan history.
        Index(
            "ix_session_journal_entries_kind",
            "workspace_id",
            "conversation_id",
            "kind",
            "position",
            "created_at",
        ),
        # Pages one kind for one step, e.g. a step's newest status.
        Index(
            "ix_session_journal_entries_kind_step",
            "workspace_id",
            "conversation_id",
            "kind",
            "step",
            "position",
            "created_at",
        ),
        # One kind recorded during one automation run, e.g. its statuses for the
        # run history. A run serves a single session.
        Index(
            "ix_session_journal_entries_scheduled_task_run_id",
            "workspace_id",
            "scheduled_task_run_id",
            "conversation_id",
            "kind",
            "position",
            "created_at",
        ),
        # Pages one step's entries of every kind in order, for the step drawer.
        Index(
            "ix_session_journal_entries_step",
            "workspace_id",
            "conversation_id",
            "step",
            "position",
            "created_at",
        ),
        # Pages a saved workflow's runs in every session, newest first: each run
        # is the plan entry that named the workflow.
        Index(
            "ix_session_journal_entries_workflow",
            "workspace_id",
            "workflow_id",
            "kind",
            "created_at",
            "conversation_id",
            "position",
        ),
    )


class SqlSessionJournalHead(OmnigentBase):
    """
    SQLAlchemy model for the ``session_journal_heads`` table.

    A session's journal counter. Appends lock this row, so a session's appends
    run one at a time without waiting on its metadata row. Created by the
    session's first append and deleted with the session.

    :param conversation_id: The session (relates to ``conversations.id``; no DB
        foreign key, Rule R032).
    :param next_position: The position the session's next entry gets.
    """

    __tablename__ = "session_journal_heads"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    conversation_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    next_position: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlWorkflow(OmnigentBase):
    """
    SQLAlchemy model for the ``workflows`` table.

    A saved workflow: a named plan its owner can run. A run copies the plan into
    the session's journal, whose entries then carry the workflow's ID in
    ``session_journal_entries.workflow_id``. Workflows have no versions: an edit
    rewrites the row, and each run's journal keeps the plan it ran.

    :param id: The workflow's ID from the store's allocator, in the session ID's format
        (bare hex); by default a UUID4.
    :param user_id: The owning user, or the reserved ``local`` user in single-user mode.
    :param name: One line, e.g. ``"nightly-build"``; a run's plan takes this name.
    :param description: What the workflow is for; a run gives it to the agent as
        the goal.
    :param plan: The plan in the journal's plan format, as compressed JSON, at
        most :data:`MAX_STORED_VALUE_BYTES` bytes stored.
    :param created_at: Unix epoch seconds when the workflow was saved.
    :param updated_at: Unix epoch seconds of the last write; ``created_at`` until
        the first edit.
    """

    __tablename__ = "workflows"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # String(128) matches every other user-identity column.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # A run's plan takes this name, and plan names are at most 80 characters.
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    # Opaque user content uses the same storage envelope as journal text and plans.
    description: Mapped[bytes] = mapped_column(
        BoundedBinary(WORKFLOW_DESCRIPTION_MAX_STORED_BYTES), nullable=False
    )
    # Deferred so callers load the compressed plan explicitly.
    plan: Mapped[bytes] = mapped_column(
        BoundedBinary(MAX_STORED_VALUE_BYTES),
        nullable=False,
        deferred=True,
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    planning_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        Index("uq_workflows_user_id_name", "workspace_id", "user_id", "name", unique=True),
    )


class SqlWorkflowShare(OmnigentBase):
    """
    SQLAlchemy model for the ``workflow_shares`` table.

    One row per user or group a saved workflow is shared with. They may view, run
    and copy it, but not change it; a run is their own session, which stays theirs.
    These rows are not session grants; those stay in ``session_permissions``. Public
    shares (``__public__``) are never stored; the application enforces that.

    :param workflow_id: The workflow this share belongs to (relates to
        ``workflows.id``). Rows are deleted with their workflow by the application;
        there is no DB foreign key (schema Rule R032).
    :param user_id: The grantee, a user or group ID, e.g. ``"alice@example.com"``.
        String(128) matches ``session_permissions.user_id``.
    :param level: The permission level granted. No CHECK constraint: the permission
        store owns the set of valid levels.
    """

    __tablename__ = "workflow_shares"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    # No database default; the ORM always supplies it.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    workflow_id: Mapped[str] = mapped_column(Uuid16, primary_key=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    # Permission level code, stored as a small integer like scheduled_task_shares.level.
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        # SQLite and D1 ignore VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "length(CAST(user_id AS BLOB)) <= 512",
            name="ck_workflow_shares_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite and D1 store any value in an integer column.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_workflow_shares_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(level) = 'integer'",
            name="ck_workflow_shares_level_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Looks up the workflows shared with one user; the primary key already
        # covers the remaining columns.
        Index(
            "ix_workflow_shares_user_id",
            "workspace_id",
            "user_id",
            "workflow_id",
        ),
    )


# Largest stored (compressed) value for a new column, per the database guide.
INBOX_MAX_STORED_BYTES = 16_383


class SqlInboxItem(OmnigentBase):
    """Agent-posted Inbox suggestions, scoped to a workspace and owner.

    Agent and session relationships are maintained by application code (no DB
    foreign key, Rule R032). What the agent wrote and how the owner answered are
    two storage envelopes; the other columns route, order, and deduplicate.
    """

    __tablename__ = "inbox_items"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # The reserved "local" user in single-user mode, so the unique index applies there too.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # The session whose agent posted the item, and that agent.
    source_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    agent_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    # Versioned duplicate key: a hash of the kind, primary link, and topic.
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # INBOX_ITEM_STATUS code: unread, read, done, or dismissed.
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # What the agent posted, which a deployment may encrypt, as one storage
    # envelope: {"kind", "title", "body_md", "links", "actions", "topic",
    # "primary_link", "media"}. Always read and written together.
    content: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(max_stored_bytes=INBOX_MAX_STORED_BYTES), nullable=False
    )
    # How the owner answered, in its own envelope since it is written alone:
    # {"reason", "action", "text"}. NULL until the owner answers.
    resolution: Mapped[dict[str, Any] | None] = mapped_column(
        EnvelopedJSON(max_stored_bytes=INBOX_MAX_STORED_BYTES), nullable=True
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN (1, 2, 3, 4)", name="ck_inbox_items_status"),
        # SQLite enforces neither declared lengths nor types; these bound what it stores.
        CheckConstraint(
            "user_id IS NULL OR length(CAST(user_id AS BLOB)) <= 512",
            name="ck_inbox_items_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "dedupe_key IS NULL OR length(CAST(dedupe_key AS BLOB)) <= 512",
            name="ck_inbox_items_dedupe_key_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "content IS NULL OR length(CAST(content AS BLOB)) <= 16383",
            name="ck_inbox_items_content_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "resolution IS NULL OR length(CAST(resolution AS BLOB)) <= 16383",
            name="ck_inbox_items_resolution_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "workspace_id IS NULL OR typeof(workspace_id) = 'integer'",
            name="ck_inbox_items_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "created_at IS NULL OR typeof(created_at) = 'integer'",
            name="ck_inbox_items_created_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "resolved_at IS NULL OR typeof(resolved_at) = 'integer'",
            name="ck_inbox_items_resolved_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "expires_at IS NULL OR typeof(expires_at) = 'integer'",
            name="ck_inbox_items_expires_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(id AS BLOB)) = 16",
            name="ck_inbox_items_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(source_session_id AS BLOB)) = 16",
            name="ck_inbox_items_source_session_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(agent_id AS BLOB)) = 16",
            name="ck_inbox_items_agent_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        # Newest-first list of all of an owner's items.
        Index("ix_inbox_items_user_created", "workspace_id", "user_id", "created_at", "id"),
        # Newest-first list and bounded count of an owner's items in one status.
        Index(
            "ix_inbox_items_user_status_created",
            "workspace_id",
            "user_id",
            "status",
            "created_at",
            "id",
        ),
        # Bounded count of the items one session posted, for the per-session cap.
        Index("ix_inbox_items_session", "workspace_id", "user_id", "source_session_id", "id"),
        Index(
            "uq_inbox_items_user_dedupe_key",
            "workspace_id",
            "user_id",
            "dedupe_key",
            unique=True,
        ),
    )


# Largest stored assistant-mail envelope, the per-value limit. The store shortens a
# row's text until its envelope, cipher overhead included, fits.
ASSISTANT_MAIL_MAX_STORED_BYTES = MAX_STORED_VALUE_BYTES
# A mailbox owner's user id, compared exactly on MySQL, whose default collation
# ignores case and accents and would let two people share one mailbox.
_ASSISTANT_OWNER = String(128).with_variant(
    MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
)


class SqlAssistantMailbox(OmnigentBase):
    """
    One person's assistant mailbox: its ``seq`` counter and its doorbell's state.

    Appends lock this row to allocate ``seq``, so one owner's rows are numbered in
    write order. The doorbell sweeper finds mailboxes by ``ring_due_at`` and claims
    one by moving that value, so a single replica rings it at a time.

    :param owner_user_id: The person whose assistant reads the mailbox.
    :param next_seq: The ``seq`` the next row gets.
    :param session_id: The assistant session the doorbell last rang (relates to
        ``conversations.id``; no DB foreign key, Rule R032).
    :param ring_due_at: When the sweeper should next look, or NULL when nothing waits.
    :param ring_started_at: When the ring now in flight went out, or NULL.
    :param ring_attempts: Rings sent since the last read.
    :param unreachable_at: When the doorbell gave up; NULL while the assistant is
        reachable.
    """

    __tablename__ = "assistant_mailboxes"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    owner_user_id: Mapped[str] = mapped_column(_ASSISTANT_OWNER, primary_key=True)
    next_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    ring_due_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ring_started_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ring_attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    unreachable_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        # SQLite enforces neither declared lengths nor types; these bound what it stores.
        CheckConstraint(
            "length(CAST(owner_user_id AS BLOB)) <= 512",
            name="ck_assistant_mailboxes_owner_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_assistant_mailboxes_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "session_id IS NULL OR length(CAST(session_id AS BLOB)) = 16",
            name="ck_assistant_mailboxes_session_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        # The sweeper's global discovery of mailboxes due a look.
        Index(
            "ix_assistant_mailboxes_ring_due",
            "ring_due_at",
            "workspace_id",
            "owner_user_id",
        ),
    )


class SqlAssistantMail(OmnigentBase):
    """
    One row of a person's assistant mailbox: mail for the assistant, or its own send.

    What the row says is one storage envelope (``content``): ``text``, ``sender``
    (``name``, ``project_id``), ``refs``, and for notices and sends ``reason``,
    ``pending_id``, ``expects_reply`` and ``reply_by``. The other columns order,
    route and deduplicate rows.

    :param owner_user_id: The mailbox's owner.
    :param seq: Position in the mailbox, from ``assistant_mailboxes.next_seq``.
    :param kind: ``ASSISTANT_MAIL_KIND`` code.
    :param thread_id: The conversation the row belongs to.
    :param counterpart_session_id: The session that sent it, or that a send or
        notice is about; NULL for server-written rows like reminders.
    :param held: 1 when the per-sender limit held the row back, else 0.
    :param dedupe_key: Set on rows that must be written once, e.g. a notice for one
        undelivered message; unique per owner.
    :param deliver_at: When the row becomes readable.
    :param returned_at: When a read last returned it, which lets a later read
        acknowledge it.
    :param read_at: When the assistant acknowledged it; sends are written read.
    :param reply_due_at: A send's open reply deadline; NULL once replied to or
        noticed as overdue.
    :param replied_at: When the other session replied to a send.
    :param resolved_at: When the person marked a reminder done or cancelled it; an
        open reminder stays in their Needs-you list from ``deliver_at`` until then.
    """

    __tablename__ = "assistant_mail"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    owner_user_id: Mapped[str] = mapped_column(_ASSISTANT_OWNER, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    thread_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    counterpart_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    content: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(max_stored_bytes=ASSISTANT_MAIL_MAX_STORED_BYTES), nullable=False
    )
    held: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deliver_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    returned_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    read_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply_due_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    replied_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN (1, 2, 3, 4, 5, 6, 7)", name="ck_assistant_mail_kinds"),
        CheckConstraint("held IN (0, 1)", name="ck_assistant_mail_held"),
        CheckConstraint(
            "length(CAST(owner_user_id AS BLOB)) <= 512",
            name="ck_assistant_mail_owner_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "dedupe_key IS NULL OR length(CAST(dedupe_key AS BLOB)) <= 512",
            name="ck_assistant_mail_dedupe_key_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(content AS BLOB)) <= 16383",
            name="ck_assistant_mail_content_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_assistant_mail_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(seq) = 'integer'",
            name="ck_assistant_mail_seq_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(thread_id AS BLOB)) = 16",
            name="ck_assistant_mail_thread_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "counterpart_session_id IS NULL OR length(CAST(counterpart_session_id AS BLOB)) = 16",
            name="ck_assistant_mail_counterpart_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        # Unread rows due for reading, for a read and the next ring time.
        Index(
            "ix_assistant_mail_unread",
            "workspace_id",
            "owner_user_id",
            "read_at",
            "deliver_at",
        ),
        # One sender's recent rows, for its hourly limit and its open thread.
        Index(
            "ix_assistant_mail_counterpart",
            "workspace_id",
            "owner_user_id",
            "counterpart_session_id",
            "created_at",
        ),
        # The sweeper's global discovery of overdue replies.
        Index(
            "ix_assistant_mail_reply_due",
            "reply_due_at",
            "workspace_id",
            "owner_user_id",
            "seq",
        ),
        Index(
            "uq_assistant_mail_dedupe_key",
            "workspace_id",
            "owner_user_id",
            "dedupe_key",
            unique=True,
        ),
        # An owner's open rows of one kind by due time: due and upcoming reminders.
        Index(
            "ix_assistant_mail_open_kind",
            "workspace_id",
            "owner_user_id",
            "kind",
            "resolved_at",
            "deliver_at",
        ),
    )


class SqlScheduledTaskShare(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_task_shares`` table.

    One row per user or group an automation is shared with. Each run grants its
    session to these recipients, and they may also view the automation itself
    (read-only). These rows are not session grants; those stay in
    ``session_permissions``. Public shares (``__public__``) are never stored; the
    application enforces that.

    :param scheduled_task_id: The automation this share belongs to (relates to
        ``scheduled_tasks.id``). Rows are deleted with their task by the
        application; there is no DB foreign key (schema Rule R032).
    :param user_id: The grantee, a user or group ID, e.g. ``"alice@example.com"``.
        String(128) matches ``session_permissions.user_id``.
    :param level: The permission level granted on each run's session. No CHECK
        constraint: the permission store owns the set of valid levels.
    """

    __tablename__ = "scheduled_task_shares"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    # No database default; the ORM always supplies it.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    scheduled_task_id: Mapped[str] = mapped_column(Uuid16, primary_key=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    # Permission level code, stored as a small integer like scheduled_task_runs.status.
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        # SQLite and D1 ignore VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "length(CAST(user_id AS BLOB)) <= 512",
            name="ck_scheduled_task_shares_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite and D1 store any value in an integer column.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_scheduled_task_shares_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(level) = 'integer'",
            name="ck_scheduled_task_shares_level_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Looks up the automations shared with one user; the primary key already
        # covers the remaining columns.
        Index(
            "ix_scheduled_task_shares_user_id",
            "workspace_id",
            "user_id",
            "scheduled_task_id",
        ),
    )
