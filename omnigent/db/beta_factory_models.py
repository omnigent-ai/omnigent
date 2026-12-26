"""SQLAlchemy models for the ``beta_factory_*`` tables.

Beta Factory features keep versioned payloads in three generic tables: documents,
day-bucketed event streams, and the beta workers' leases. The tables have no foreign
keys. Core owns their shape, as it owns the migration, and ``omnigent.db``
registers them on the shared metadata; only ``omnigent.factory.beta`` reads or
writes them. Beta data may be lost or reset, and a breaking change makes a new
``_v2`` table rather than altering one of these (see "Beta tables" in
``docs/DATABASE_BEST_PRACTICES.md``).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, Index, Integer, SmallInteger
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import OmnigentBase, Uuid16, current_workspace_id, sqlite_value_checks
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, EnvelopedJSON

# Byte caps for each column, envelope framing included.
BETA_FACTORY_DOC_KEY_MAX_BYTES = 128
BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES = 16_383
BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES = 4_096
BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES = 8_192


class SqlBetaFactoryDoc(OmnigentBase):
    """
    SQLAlchemy model for the ``beta_factory_docs`` table.

    One small versioned document per ``(project, kind, key)``, such as a KPI
    definition or a project's memory entry.

    :param project_id: The owning project or a reserved scope. User-scoped documents
        currently share a scope and carry the user hash in their document keys.
    :param kind: Document kind code from the beta kind registry.
    :param doc_key: The document's key within its kind, as bytes.
    :param payload: ``{"v": n, ...}`` as one storage envelope.
    :param expires_day: Days since the epoch (UTC) after which the purge job deletes
        the document, or NULL to keep it as long as the project.
    """

    __tablename__ = "beta_factory_docs"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    kind: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    doc_key: Mapped[bytes] = mapped_column(
        BoundedBinary(BETA_FACTORY_DOC_KEY_MAX_BYTES), primary_key=True
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    # Unix epoch seconds.
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_day: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "beta_factory_docs",
            binary_bytes={
                "doc_key": BETA_FACTORY_DOC_KEY_MAX_BYTES,
                "payload": BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
            },
            uuids=("project_id",),
            integers=("workspace_id", "kind", "updated_at", "expires_day"),
        ),
        Index(
            "ix_beta_factory_docs_oldest",
            "workspace_id",
            "project_id",
            "kind",
            "updated_at",
            "doc_key",
        ),
        # The purge job's bounded batches of expired documents, oldest day first.
        Index(
            "ix_beta_factory_docs_expiry",
            "expires_day",
            "workspace_id",
            "project_id",
            "kind",
            "doc_key",
        ),
    )


class SqlBetaFactoryEvent(OmnigentBase):
    """
    SQLAlchemy model for the ``beta_factory_events`` table.

    Insert-only entries in a project's event streams, such as usage or cost
    deltas, bucketed by day so reads take a bounded day range and the purge job
    drops whole old days.

    :param stream: Stream code from the beta kind registry.
    :param day: Days since the epoch (UTC).
    :param id: Time-ordered UUID.
    :param payload: The entry as one storage envelope.
    """

    __tablename__ = "beta_factory_events"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    stream: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    day: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "beta_factory_events",
            binary_bytes={"payload": BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES},
            uuids=("project_id", "id"),
            integers=("workspace_id", "stream", "day", "created_at"),
        ),
        # All-stream retention, including unknown and retired streams.
        Index(
            "ix_beta_factory_events_purge",
            "day",
            "workspace_id",
            "project_id",
            "stream",
            "id",
        ),
        # The purge job's bounded batches of one stream's old days, across projects.
        Index(
            "ix_beta_factory_events_purge_by_stream",
            "stream",
            "day",
            "workspace_id",
            "project_id",
            "id",
        ),
    )


class SqlBetaFactoryQueue(OmnigentBase):
    """
    SQLAlchemy model for the ``beta_factory_queue`` table.

    The beta workers' leases and saved progress. A worker takes or renews its
    lease under code 0, and deletes the row when its pass is complete.

    :param queue: The reserved worker-lease code, 0.
    :param project_id: The reserved workspace scope.
    :param due_at: Unix epoch seconds when the lease expires.
    :param lease_until: Unix epoch seconds until which a worker holds the row, or NULL.
    :param attempts: Unused for worker leases; kept at 0.
    :param payload: The lease holder and saved progress in a default-domain envelope.
    """

    __tablename__ = "beta_factory_queue"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    queue: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    due_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lease_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "beta_factory_queue",
            binary_bytes={"payload": BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES},
            uuids=("id", "project_id"),
            integers=("workspace_id", "queue", "due_at", "lease_until", "attempts", "created_at"),
        ),
        # The bounded purge of abandoned worker leases, earliest expiry first.
        Index("ix_beta_factory_queue_due", "workspace_id", "queue", "due_at", "id"),
    )
