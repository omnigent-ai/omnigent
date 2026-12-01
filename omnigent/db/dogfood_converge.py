"""Converge a ticket-board dogfood database onto the upstream Factory schema, once.

Fork-only. :func:`run_converge` (``omnigent debug dogfood-converge``) applies revision
:data:`CONVERGE_REVISION` from ``migrations/converge/``, which normal startup and test
fixtures never load, then stamps upstream :data:`UPSTREAM_REVISION`.

Each step runs once: it commits together with its row in :data:`STEPS_TABLE`, and a
re-run skips finished steps. Every step also tolerates its own partial work (DDL that
committed on MySQL or Lakebase, copy batches that committed), so a failed run is
retried by running the command again. Old tables are dropped only in the last step,
after the copies are counted.

Kept for converge-2, which exports them through the upstream stores: the branch's beta
source tables, ``project_ticket_reads``, ``projects.mandate_proposals`` and
``omnigent_conversation_metadata.attention_*``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import command, op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db import compression
from omnigent.db.db_models import Uuid16
from omnigent.db.dogfood_stages import validate_stages
from omnigent.db.envelope import open_envelope, open_text, seal_text
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision
from omnigent.entities.project import PROJECT_MANDATE_MAX_BYTES
from omnigent.errors import OmnigentError

_logger = logging.getLogger(__name__)

BRANCH_HEAD = "bfb223ba0a8b"
CONVERGE_REVISION = "dd2519120462"
UPSTREAM_REVISION = "b6331f2646e7"
STEPS_TABLE = "converge_dogfood_steps"
LEGACY_SUFFIX = "__branch"
CORE_TABLES = (
    "project_tickets",
    "project_ticket_events",
    "project_ticket_sessions",
    "project_identities",
    "project_shares",
)
LEAD_IDENTITY_ID = bytes.fromhex("00000000000000000000000000000001")
LEAD_NAME = "Lead"
#: Upstream's identity limits (``omnigent/factory/identity_store.py``): identities per
#: project, the Lead aside and retired ones included; a name's length; a retire reason's.
IDENTITY_MAX_COUNT = 20
IDENTITY_NAME_MAX_CHARS = 60
RETIRE_REASON_MAX_CHARS = 200
#: Upstream's most projects whose Lead may read one board (5a's ``validate_board_readers``).
MAX_BOARD_READERS = 20
LEVEL_EDIT = 2
LEVEL_MANAGE = 3
_ROLE_LEVELS = {"member": LEVEL_EDIT, "manager": LEVEL_MANAGE}
RELATED_IDS_MAX = 32
BATCH_ROWS = 500
PROJECT_BATCH = 200
#: The project store's cap on a stored config's JSON text.
CONFIG_MAX_SERIALIZED_LEN = 64 * 1024

_CHARTER_KEY = "_omnigent_lead_charter"
_LEAD_REMOVED_KEY = "_omnigent_lead_removed"
_APPROVERS_KEY = "product_approvers"
_RETIRED_ROLES_KEY = "_omnigent_retired_roles"
_ROUTER_KEY = "_omnigent_router_identity"
_ROLLOVER_KEY = "orchestrator_rollover"
_BOARD_READERS_KEY = "board_readers"
# Moved into ``config.factory`` under the same name.
_MOVED_KEYS = ("landing",)
# Moved into ``config.factory`` after a check or a reshape (E.3), or dropped.
_RESHAPED_KEYS = (_BOARD_READERS_KEY, _RETIRED_ROLES_KEY, _ROUTER_KEY, _ROLLOVER_KEY)
_DROPPED_KEYS = ("_omnigent_retired_main_sessions", "_omnigent_description")
# Names upstream keeps for the Lead.
_LEAD_NAMES = frozenset({"lead", "orchestrator"})
_LEAD_HEX = LEAD_IDENTITY_ID.hex()
# Same fallback the branch used when it gave every ticket a stage (d8e2b5a7c901).
_STATUS_STAGES = {0: "open", 1: "in_progress", 2: "done", 3: "planning", 4: "review"}
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_CONVERGE_DIR = Path(__file__).parent / "migrations" / "converge"
_VERSIONS_DIR = Path(__file__).parent / "migrations" / "versions"

# Step names, plus per-project markers: "project:<ws>:<id>" and "lead_removed:<ws>:<id>".
_STEPS = sa.Table(STEPS_TABLE, sa.MetaData(), sa.Column("step", sa.String(128), primary_key=True))


# ── Upstream DDL (d708d1f74e10 and 086cb9e32408, unchanged) ─────────────────


def _binary(max_bytes: int) -> sa.types.TypeEngine[bytes]:
    return sa.LargeBinary().with_variant(VARBINARY(max_bytes), "mysql")


def _sqlite_checks(
    table: str,
    text_chars: dict[str, int] | None = None,
    binary_bytes: dict[str, int] | None = None,
    uuids: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> list[sa.CheckConstraint]:
    bounds = [
        *(
            (c, f"length(CAST({c} AS BLOB)) <= {n * 4}", "bytes")
            for c, n in (text_chars or {}).items()
        ),
        *(
            (c, f"length(CAST({c} AS BLOB)) <= {n}", "bytes")
            for c, n in (binary_bytes or {}).items()
        ),
        *((c, f"length(CAST({c} AS BLOB)) = 16", "uuid") for c in uuids),
        *((c, f"typeof({c}) = 'integer'", "integer") for c in integers),
    ]
    return [
        sa.CheckConstraint(f"{c} IS NULL OR {condition}", name=f"ck_{table}_{c}_{suffix}")
        for c, condition, suffix in bounds
    ]


def _column(name: str, kind: Any, nullable: bool = False) -> sa.Column[Any]:
    return sa.Column(name, kind, nullable=nullable)


def upstream_tables(dialect: str) -> dict[str, sa.Table]:
    """The five core and three beta tables exactly as upstream creates them on *dialect*."""
    metadata = sa.MetaData()
    sqlite = dialect in _SQLITE_FAMILY
    ws, big, i32, i16 = "workspace_id", sa.BigInteger(), sa.Integer(), sa.SmallInteger()

    def table(name: str, columns: list, key: list[str], indexes: dict, **bounds: Any) -> sa.Table:
        return sa.Table(
            name,
            metadata,
            *columns,
            sa.PrimaryKeyConstraint(*key),
            *(_sqlite_checks(name, **bounds) if sqlite else ()),
            *(sa.Index(index, *cols) for index, cols in indexes.items()),
        )

    tables = [
        table(
            "project_tickets",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("id", Uuid16()),
                _column("title", _binary(1_024)),
                _column("description", _binary(16_383)),
                _column("stage_id", sa.String(64)),
                _column("tags", _binary(4_096)),
                _column("related_ids", _binary(1_024), True),
                _column("latest_update", _binary(2_048)),
                _column("requested_by", sa.String(256), True),
                _column("comment_count", i32),
                _column("next_event_position", i32),
                _column("created_at", big),
                _column("updated_at", big),
            ],
            [ws, "project_id", "id"],
            {
                "ix_project_tickets_created": [ws, "project_id", "created_at", "id"],
                "ix_project_tickets_stage": [ws, "project_id", "stage_id", "created_at", "id"],
            },
            text_chars={"stage_id": 64, "requested_by": 256},
            binary_bytes={
                "title": 1_024,
                "description": 16_383,
                "tags": 4_096,
                "related_ids": 1_024,
                "latest_update": 2_048,
            },
            uuids=("project_id", "id"),
            integers=(ws, "comment_count", "next_event_position", "created_at", "updated_at"),
        ),
        table(
            "project_ticket_events",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("ticket_id", Uuid16()),
                _column("id", Uuid16()),
                _column("position", i32),
                _column("kind", i16),
                _column("user_id", sa.String(128), True),
                _column("session_id", Uuid16(), True),
                _column("agent_id", Uuid16(), True),
                _column("payload", _binary(16_383)),
                _column("created_at", big),
                _column("notification_state", i16),
            ],
            [ws, "project_id", "ticket_id", "id"],
            {
                "ix_project_ticket_events_position": [
                    ws,
                    "project_id",
                    "ticket_id",
                    "position",
                    "id",
                ],
                "ix_project_ticket_events_kind": [
                    ws,
                    "project_id",
                    "ticket_id",
                    "kind",
                    "position",
                    "id",
                ],
                "ix_project_ticket_events_notification": [
                    "notification_state",
                    ws,
                    "project_id",
                    "ticket_id",
                    "position",
                    "id",
                ],
            },
            text_chars={"user_id": 128},
            binary_bytes={"payload": 16_383},
            uuids=("project_id", "ticket_id", "id", "session_id", "agent_id"),
            integers=(ws, "position", "kind", "created_at", "notification_state"),
        ),
        table(
            "project_ticket_sessions",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("ticket_id", Uuid16()),
                _column("session_id", Uuid16()),
                _column("involvement", _binary(2_048), True),
                _column("created_at", big),
            ],
            [ws, "project_id", "ticket_id", "session_id"],
            {},
            binary_bytes={"involvement": 2_048},
            uuids=("project_id", "ticket_id", "session_id"),
            integers=(ws, "created_at"),
        ),
        table(
            "project_identities",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("id", Uuid16()),
                _column("name", _binary(1_024)),
                _column("instructions", _binary(16_383)),
                _column("session_overrides", _binary(16_383), True),
                _column("active_session_id", Uuid16(), True),
                _column("created_by_session_id", Uuid16(), True),
                _column("created_at", big),
                _column("updated_at", big, True),
            ],
            [ws, "project_id", "id"],
            {"ix_project_identities_created": [ws, "project_id", "created_at", "id"]},
            binary_bytes={"name": 1_024, "instructions": 16_383, "session_overrides": 16_383},
            uuids=("project_id", "id", "active_session_id", "created_by_session_id"),
            integers=(ws, "created_at", "updated_at"),
        ),
        table(
            "project_shares",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("user_id", sa.String(128)),
                _column("level", i16),
                _column("created_at", big),
                _column("created_by", sa.String(128), True),
            ],
            [ws, "project_id", "user_id"],
            {"ix_project_shares_user": [ws, "user_id", "project_id"]},
            text_chars={"user_id": 128, "created_by": 128},
            uuids=("project_id",),
            integers=(ws, "level", "created_at"),
        ),
        table(
            "beta_factory_docs",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("kind", i16),
                _column("doc_key", _binary(128)),
                _column("payload", _binary(16_383)),
                _column("updated_at", big),
                _column("expires_day", i32, True),
            ],
            [ws, "project_id", "kind", "doc_key"],
            {"ix_beta_factory_docs_expiry": ["expires_day", ws, "project_id", "kind", "doc_key"]},
            binary_bytes={"doc_key": 128, "payload": 16_383},
            uuids=("project_id",),
            integers=(ws, "kind", "updated_at", "expires_day"),
        ),
        table(
            "beta_factory_events",
            [
                _column(ws, big),
                _column("project_id", Uuid16()),
                _column("stream", i16),
                _column("day", i32),
                _column("id", Uuid16()),
                _column("payload", _binary(4_096)),
                _column("created_at", big),
            ],
            [ws, "project_id", "stream", "day", "id"],
            {"ix_beta_factory_events_purge": ["day", ws, "project_id", "stream", "id"]},
            binary_bytes={"payload": 4_096},
            uuids=("project_id", "id"),
            integers=(ws, "stream", "day", "created_at"),
        ),
        table(
            "beta_factory_queue",
            [
                _column(ws, big),
                _column("queue", i16),
                _column("id", Uuid16()),
                _column("project_id", Uuid16()),
                _column("due_at", big),
                _column("lease_until", big, True),
                _column("attempts", i16),
                _column("payload", _binary(8_192)),
                _column("created_at", big),
            ],
            [ws, "queue", "id"],
            {"ix_beta_factory_queue_due": [ws, "queue", "due_at", "id"]},
            binary_bytes={"payload": 8_192},
            uuids=("id", "project_id"),
            integers=(ws, "queue", "due_at", "lease_until", "attempts", "created_at"),
        ),
    ]
    return {t.name: t for t in tables}


# ── Step bookkeeping ────────────────────────────────────────────────────────


def _bind() -> sa.Connection:
    return op.get_bind()


def _inspect() -> sa.Inspector:
    return sa.inspect(_bind())


def _checkpoint() -> None:
    """Commit the work so far, so a later failure keeps it."""
    with op.get_context().autocommit_block():
        pass


def _ensure_table(table: sa.Table) -> None:
    """Create *table* and any of its indexes a partial earlier attempt left out."""
    if not _inspect().has_table(table.name):
        table.create(_bind())
    existing = {index["name"] for index in _inspect().get_indexes(table.name)}
    for index in table.indexes:
        if index.name not in existing:
            index.create(_bind())


def _table(name: str, *columns: str) -> sa.TableClause:
    return sa.table(name, *(sa.column(c) for c in columns))


def _exists(source: sa.TableClause, *where: Any) -> bool:
    stmt = sa.select(sa.literal(1)).select_from(source).where(*where).limit(1)
    return _bind().execute(stmt).first() is not None


# ── Core tables ─────────────────────────────────────────────────────────────


def _set_aside(name: str) -> None:
    """Rename the branch's *name* to its legacy name, freeing its index and key names."""
    legacy = name + LEGACY_SUFFIX
    if not _inspect().has_table(legacy):
        for index in _inspect().get_indexes(name):
            if index["name"]:
                op.drop_index(index["name"], table_name=name)
        op.rename_table(name, legacy)
    if _bind().dialect.name == "postgresql":
        key = _inspect().get_pk_constraint(legacy)["name"]
        if key == f"{name}_pkey":
            op.execute(f'ALTER TABLE "{legacy}" RENAME CONSTRAINT "{key}" TO "{legacy}_pkey"')


def _keyset_pages(
    name: str, columns: Sequence[str], key: Sequence[str], after: tuple[Any, ...] | None, size: int
) -> Iterator[list[dict[str, Any]]]:
    """Pages of *columns* from *name* in *key* order, starting after *after*."""
    source = _table(name, *dict.fromkeys([*key, *columns]))
    order = tuple(source.c[c] for c in key)
    while True:
        stmt = sa.select(*source.c).order_by(*order).limit(size)
        if after is not None:
            stmt = stmt.where(keyset_after(_bind().dialect.name, order, after))
        rows = [dict(zip(row._fields, row, strict=True)) for row in _bind().execute(stmt)]
        if not rows:
            return
        yield rows
        after = tuple(rows[-1][c] for c in key)


def _copy(
    target: sa.Table, read: Sequence[str], transform: Callable[[list[dict]], list[dict]]
) -> None:
    """Copy the legacy rows of *target* it doesn't hold yet, one committed batch at a time.

    Batches go in primary-key order, so the target's largest key marks where to resume.
    """
    key = [c.name for c in target.primary_key.columns]
    # Untyped, so keys come back as the raw bytes the legacy table holds.
    plain = _table(target.name, *(c.name for c in target.columns))
    newest = sa.select(*(plain.c[c] for c in key)).order_by(*(plain.c[c].desc() for c in key))
    last = _bind().execute(newest.limit(1)).first()
    legacy = target.name + LEGACY_SUFFIX
    for rows in _keyset_pages(legacy, read, key, tuple(last) if last else None, BATCH_ROWS):
        _bind().execute(sa.insert(plain), transform(rows))
        _checkpoint()


def _same(columns: Sequence[str]) -> Callable[[list[dict]], list[dict]]:
    return lambda rows: [{c: row[c] for c in columns} for row in rows]


def _related_ids(rows: list[dict[str, Any]]) -> dict[tuple[Any, Any, bytes], list[bytes]]:
    """Each ticket's related ticket ids from ``project_ticket_links``, oldest link first."""
    links = _table(
        "project_ticket_links",
        "workspace_id",
        "project_id",
        "ticket_id",
        "related_ticket_id",
        "created_at",
    )
    groups: dict[tuple[Any, Any], list[bytes]] = {}
    for row in rows:
        groups.setdefault((row["workspace_id"], row["project_id"]), []).append(row["id"])
    related: dict[tuple[Any, Any, bytes], list[bytes]] = {}
    for (workspace_id, project_id), ids in groups.items():
        stmt = (
            sa.select(links.c.ticket_id, links.c.related_ticket_id)
            .where(
                links.c.workspace_id == workspace_id,
                links.c.project_id == project_id,
                sa.or_(links.c.ticket_id.in_(ids), links.c.related_ticket_id.in_(ids)),
            )
            .order_by(links.c.created_at, links.c.ticket_id, links.c.related_ticket_id)
        )
        for first, second in _bind().execute(stmt):
            for ticket, other in ((first, second), (second, first)):
                found = related.setdefault((workspace_id, project_id, bytes(ticket)), [])
                if ticket != other and bytes(other) not in found:
                    found.append(bytes(other))
    return related


def _tickets(columns: Sequence[str]) -> Callable[[list[dict]], list[dict]]:
    kept = [c for c in columns if c not in ("stage_id", "related_ids")]

    def transform(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        related = _related_ids(rows)
        converted = []
        for row in rows:
            ids = related.get((row["workspace_id"], row["project_id"], bytes(row["id"])), [])
            if len(ids) > RELATED_IDS_MAX:
                _logger.warning(
                    "Project %s ticket %s keeps its %d oldest links; dropped %s",
                    bytes(row["project_id"]).hex(),
                    bytes(row["id"]).hex(),
                    RELATED_IDS_MAX,
                    ", ".join(dropped.hex() for dropped in ids[RELATED_IDS_MAX:]),
                )
            converted.append(
                {
                    **{c: row[c] for c in kept},
                    "stage_id": row["stage_id"] or _STATUS_STAGES.get(row["status"], "open"),
                    "related_ids": b"".join(ids[:RELATED_IDS_MAX]) or None,
                }
            )
        return converted

    return transform


def _report_retired_ticket_fields(source: str) -> None:
    """Log how many tickets hold retired fields that upstream has no column for."""
    counts = {
        column: _count(source, sa.column(column).is_not(None))
        for column in ("plan", "review_summary", "completion_summary")
    }
    _logger.warning(
        "Not carried (no upstream column): %s",
        ", ".join(f"{count} tickets with a {column}" for column, count in counts.items()),
    )


def encode_overrides(overrides: dict[str, Any]) -> bytes | None:
    """``session_overrides`` as upstream's identity store writes it, or ``None`` for none."""
    if not overrides:
        return None
    return compression.encode(json.dumps(overrides, separators=(",", ":"), sort_keys=True))


def _agent_project(workspace_id: int, agent_id: bytes) -> tuple[bool, bytes | None]:
    """Whether the agent exists, and the project it belongs to."""
    agents = _table("agents", "workspace_id", "id", "project_id")
    found = (
        _bind()
        .execute(
            sa.select(agents.c.project_id).where(
                agents.c.workspace_id == workspace_id, agents.c.id == agent_id
            )
        )
        .first()
    )
    return (found is not None, bytes(found[0]) if found and found[0] is not None else None)


def _agent_override(row: dict[str, Any]) -> str | None:
    """The role's project agent if it exists in this project, else its base agent if that
    exists, else ``None`` (inherit the project's). Each fallback is logged."""
    where = f"Project {bytes(row['project_id']).hex()} identity {bytes(row['id']).hex()}"
    base = row["agent_id"] or None
    if row["project_agent_id"]:
        project_agent = bytes(row["project_agent_id"])
        exists, owner = _agent_project(row["workspace_id"], project_agent)
        if exists and owner == bytes(row["project_id"]):
            if base and base != project_agent.hex():
                _logger.warning(
                    "%s: project agent %s replaces base agent %s", where, project_agent.hex(), base
                )
            return project_agent.hex()
        _logger.warning(
            "%s: project agent %s %s; falling back to the base agent",
            where,
            project_agent.hex(),
            "belongs to another project" if exists else "doesn't exist",
        )
    if base is None:
        return None
    try:
        base_exists = _agent_project(row["workspace_id"], bytes.fromhex(base))[0]
    except ValueError:
        base_exists = False
    if not base_exists:
        _logger.warning("%s: base agent %s doesn't exist; dropped, so it inherits", where, base)
        return None
    return base


def _identities(columns: Sequence[str]) -> Callable[[list[dict]], list[dict]]:
    kept = [c for c in columns if c != "session_overrides"]

    def transform(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # ``scope`` has no upstream target and goes with the legacy table.
        converted = []
        for row in rows:
            overrides = {
                "agent_id": _agent_override(row),
                "model": row["model"],
                "effort": row["effort"],
            }
            converted.append(
                {
                    **{c: row[c] for c in kept},
                    "session_overrides": encode_overrides(
                        {k: v for k, v in overrides.items() if v}
                    ),
                }
            )
        return converted

    return transform


def _role_level(row: dict[str, Any]) -> int:
    """The level for a share's role; any role but member and manager stops the converge."""
    level = _ROLE_LEVELS.get(row["role"])
    if level is None:
        raise RuntimeError(
            f"project {bytes(row['project_id']).hex()} shares role {row['role']!r} with"
            f" {row['user_id']}, which has no level; fix it, then run the converge again"
        )
    return level


def _shares(columns: Sequence[str]) -> Callable[[list[dict]], list[dict]]:
    kept = [c for c in columns if c != "level"]
    return lambda rows: [{**{c: row[c] for c in kept}, "level": _role_level(row)} for row in rows]


def _check_share_roles() -> None:
    """Stop before any change if a share holds a role with no level."""
    legacy = "project_shares" + LEGACY_SUFFIX
    source = legacy if _inspect().has_table(legacy) else "project_shares"
    key = ("workspace_id", "project_id", "user_id")
    for shares in _keyset_pages(source, ("role",), key, None, BATCH_ROWS):
        for share in shares:
            _role_level(share)


def _converge_core(name: str) -> None:
    target = upstream_tables(_bind().dialect.name)[name]
    columns = [c.name for c in target.columns]
    copies = {
        "project_tickets": (
            [c for c in columns if c != "related_ids"] + ["status"],
            _tickets(columns),
        ),
        "project_identities": (
            [c for c in columns if c != "session_overrides"]
            + ["agent_id", "model", "effort", "project_agent_id"],
            _identities(columns),
        ),
        "project_shares": ([c for c in columns if c != "level"] + ["role"], _shares(columns)),
    }
    read, transform = copies.get(name, (columns, _same(columns)))
    _set_aside(name)
    if name == "project_tickets":
        _report_retired_ticket_fields(name + LEGACY_SUFFIX)
    _ensure_table(target)
    _copy(target, read, transform)


def _create_beta_tables() -> None:
    tables = upstream_tables(_bind().dialect.name)
    for name in ("beta_factory_docs", "beta_factory_events", "beta_factory_queue"):
        _ensure_table(tables[name])


# ── Projects: the Lead, approvers and the opt-in ────────────────────────────


def _decode_config(stored: Any) -> dict[str, Any]:
    text = compression.decode(stored)
    decoded = json.loads(text) if text else {}
    return decoded if isinstance(decoded, dict) else {}


def _approvers(config: dict[str, Any], owner: str | None) -> list[str]:
    listed = config.get(_APPROVERS_KEY)
    users = (
        entry.strip()
        for entry in (listed if isinstance(listed, list) else [])
        if isinstance(entry, str)
    )
    return [user for user in dict.fromkeys(users) if user and user != owner and len(user) <= 128]


def _grant_manage(project: dict[str, Any], user_id: str) -> bool:
    """Raise a product approver's existing share to MANAGE, in any letter case.

    An approver with no share is left out, so the converge never gives anyone access
    to a project they couldn't open before.

    :returns: Whether the approver had a share.
    """
    shares = _table(
        "project_shares",
        "workspace_id",
        "project_id",
        "user_id",
        "level",
        "created_at",
        "created_by",
    )
    where = (
        shares.c.workspace_id == project["workspace_id"],
        shares.c.project_id == project["id"],
        sa.func.lower(shares.c.user_id) == user_id.lower(),
    )
    matched = _bind().execute(sa.select(shares.c.user_id, shares.c.level).where(*where)).all()
    if not matched:
        return False
    raised = [row.user_id for row in matched if row.level != LEVEL_MANAGE]
    if raised:
        _bind().execute(sa.update(shares).where(*where).values(level=LEVEL_MANAGE))
    for stored in raised:
        if stored != user_id:
            # Only case folding tied this share to the approver, so the owner should see it.
            _logger.warning(
                "Project %s: product approver %s matches %s's share only by letter case;"
                " raised to MANAGE",
                bytes(project["id"]).hex(),
                user_id,
                stored,
            )
    return True


def _identities_table() -> sa.TableClause:
    return _table(
        "project_identities",
        "workspace_id",
        "project_id",
        "id",
        "name",
        "instructions",
        "session_overrides",
        "active_session_id",
        "created_by_session_id",
        "created_at",
        "updated_at",
    )


def _identity_names(project: dict[str, Any]) -> dict[str, str]:
    """The project's upstream identity rows by id, with their names; at most 21 rows."""
    identities = _identities_table()
    rows = _bind().execute(
        sa.select(identities.c.id, identities.c.name).where(
            identities.c.workspace_id == project["workspace_id"],
            identities.c.project_id == project["id"],
        )
    )
    return {bytes(row[0]).hex(): open_text(row[1], max_decoded_bytes=1_024) for row in rows}


def _identity_ids(project: dict[str, Any]) -> set[str]:
    """The ids of the project's identity rows other than the Lead, read-only.

    Before the identities are copied, and while a copy is under way, they're in the
    branch's table; afterwards, in upstream's.
    """
    name = "project_identities"
    if _inspect().has_table(name + LEGACY_SUFFIX):
        name += LEGACY_SUFFIX
    identities = _table(name, "workspace_id", "project_id", "id")
    rows = _bind().execute(
        sa.select(identities.c.id).where(
            identities.c.workspace_id == project["workspace_id"],
            identities.c.project_id == project["id"],
        )
    )
    return {bytes(row[0]).hex() for row in rows} - {_LEAD_HEX}


def _insert_retired(project: dict[str, Any], role: RetiredRole, name: str) -> None:
    """Recreate a retired role's identity row from its snapshot (E.3.1)."""
    snapshot = role.snapshot
    project_agent = identity_hex(snapshot.get("project_agent_id"))
    agent = snapshot.get("agent_id")
    source = {
        "workspace_id": project["workspace_id"],
        "project_id": project["id"],
        "id": bytes.fromhex(role.identity_id),
        "agent_id": agent if isinstance(agent, str) else None,
        "project_agent_id": bytes.fromhex(project_agent) if project_agent else None,
    }
    overrides = {
        "agent_id": _agent_override(source),
        "model": snapshot.get("model") if isinstance(snapshot.get("model"), str) else None,
        "effort": snapshot.get("effort") if isinstance(snapshot.get("effort"), str) else None,
    }
    instructions = snapshot.get("instructions")
    created_by = identity_hex(snapshot.get("created_by_session_id"))
    created_at = snapshot.get("created_at")
    if not isinstance(created_at, int) or isinstance(created_at, bool) or created_at < 0:
        created_at = role.retired_at
    _bind().execute(
        sa.insert(_identities_table()).values(
            workspace_id=project["workspace_id"],
            project_id=project["id"],
            id=bytes.fromhex(role.identity_id),
            name=seal_text(name),
            instructions=seal_text(instructions if isinstance(instructions, str) else ""),
            session_overrides=encode_overrides({k: v for k, v in overrides.items() if v}),
            active_session_id=None,
            created_by_session_id=bytes.fromhex(created_by) if created_by else None,
            created_at=created_at,
            updated_at=None,
        )
    )


def _checked_router(
    project_hex: str, value: object, ids: set[str], retired: Mapping[str, Any]
) -> str | None:
    """The router identity to keep: one of *ids* that isn't retired; anything else is dropped.

    Upstream then routes to the Lead, else the oldest active identity.
    """
    if value is None:
        return None
    router = router_identity(value)
    if router is not None and router in ids and router not in retired:
        return router
    problem = (
        "isn't an identity id"
        if router is None
        else "is retired"
        if router in retired
        else "names no identity"
    )
    _logger.warning(
        "Project %s: dropped the router identity %r, which %s", project_hex, value, problem
    )
    return None


def _insert_lead(project: dict[str, Any], charter: str) -> None:
    identities = _identities_table()
    key = (
        identities.c.workspace_id == project["workspace_id"],
        identities.c.project_id == project["id"],
    )
    if _exists(identities, *key, identities.c.id == LEAD_IDENTITY_ID):
        return
    _bind().execute(
        sa.insert(identities).values(
            workspace_id=project["workspace_id"],
            project_id=project["id"],
            id=LEAD_IDENTITY_ID,
            name=seal_text(LEAD_NAME),
            instructions=seal_text(charter),
            session_overrides=None,
            active_session_id=project["main_session_id"] or project["orchestrator_session_id"],
            created_by_session_id=None,
            created_at=project["created_at"],
            updated_at=None,
        )
    )


def _has_factory_data(project: dict[str, Any], charter: str) -> bool:
    if (
        project["ticket_stages"] is not None
        or project["main_session_id"]
        or project["orchestrator_session_id"]
    ):
        return True
    if charter:
        return True
    tickets = _table("project_tickets", "workspace_id", "project_id")
    identities = _table("project_identities", "workspace_id", "project_id", "id")
    return _exists(
        tickets,
        tickets.c.workspace_id == project["workspace_id"],
        tickets.c.project_id == project["id"],
    ) or _exists(
        identities,
        identities.c.workspace_id == project["workspace_id"],
        identities.c.project_id == project["id"],
        identities.c.id != LEAD_IDENTITY_ID,
    )


def identity_hex(value: object) -> str | None:
    """*value* as a bare 32-hex identity id, or ``None`` if it isn't one."""
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value.strip()).hex
    except ValueError:
        return None


def board_readers(value: object, project_hex: str) -> tuple[list[str], int]:
    """The board readers 5a's rule keeps from *value*, in order, and how many it drops.

    5a keeps at most :data:`MAX_BOARD_READERS` distinct project ids, never the project
    itself.
    """
    if not isinstance(value, list):
        # 5a takes only a list, and the branch read anything else as none.
        return [], 0 if value is None else 1
    entries: list[object] = list(value)
    kept: list[str] = []
    for entry in entries:
        # 5a takes only bare lowercase 32-hex ids.
        if not isinstance(entry, str) or len(entry) != 32 or identity_hex(entry) != entry:
            continue
        if entry != project_hex and entry not in kept and len(kept) < MAX_BOARD_READERS:
            kept.append(entry)
    return kept, len(entries) - len(kept)


def rollover_settings(value: object) -> tuple[dict[str, Any] | None, list[str]]:
    """The rollover settings to keep from *value*, and the keys dropped.

    Only ``enabled`` (a boolean), ``items`` (a positive integer) and ``context_ratio``
    (above 0, at most 1) are kept, as the branch read them.
    """
    if value is None:
        return None, []
    if not isinstance(value, dict):
        return None, [_ROLLOVER_KEY]
    kept: dict[str, Any] = {}
    enabled, items, ratio = value.get("enabled"), value.get("items"), value.get("context_ratio")
    if isinstance(enabled, bool):
        kept["enabled"] = enabled
    if isinstance(items, int) and not isinstance(items, bool) and items > 0:
        kept["items"] = items
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and 0 < ratio <= 1:
        kept["context_ratio"] = ratio
    return kept or None, sorted(set(value) - set(kept))


def router_identity(value: object) -> str | None:
    """The identity id a branch router setting names; ``orchestrator`` means the Lead."""
    if isinstance(value, str) and value.strip().casefold() in _LEAD_NAMES:
        return _LEAD_HEX
    return identity_hex(value)


@dataclass(frozen=True)
class RetiredRole:
    """One of the branch's retired-role snapshots, checked."""

    identity_id: str
    name: str
    retired_at: int
    snapshot: Mapping[str, Any]

    @property
    def reason(self) -> str:
        """The reason, trimmed and cut to :data:`RETIRE_REASON_MAX_CHARS`."""
        reason = self.snapshot.get("reason")
        return reason.strip()[:RETIRE_REASON_MAX_CHARS] if isinstance(reason, str) else ""

    def entry(self) -> dict[str, Any]:
        """Its ``factory.retired_roles`` entry."""
        return {"retired_at": self.retired_at, "reason": self.reason}


def retired_roles(project_hex: str, value: object) -> list[RetiredRole]:
    """The branch's retired-role snapshots in *value*, newest retirement first.

    :raises RuntimeError: Naming the project and id, for a key that isn't an identity
        id, the Lead's id, a snapshot without a name, or a ``retired_at`` that isn't a
        non-negative integer.
    """
    if value is None:
        return []
    if not isinstance(value, dict):
        raise RuntimeError(
            f"project {project_hex}'s {_RETIRED_ROLES_KEY} isn't a map of retired roles;"
            " fix it, then run the converge again"
        )
    roles: list[RetiredRole] = []
    for key, snapshot in value.items():
        problem = None
        identity_id = identity_hex(key)
        name = snapshot.get("name") if isinstance(snapshot, dict) else None
        retired_at = snapshot.get("retired_at") if isinstance(snapshot, dict) else None
        if identity_id is None:
            problem = "its key isn't an identity id"
        elif identity_id == _LEAD_HEX:
            problem = "it's the Lead, which can't be retired"
        elif not isinstance(name, str) or not name.strip():
            problem = "it has no name"
        elif not isinstance(retired_at, int) or isinstance(retired_at, bool) or retired_at < 0:
            problem = "its retired_at isn't a non-negative integer"
        if problem is not None:
            raise RuntimeError(
                f"project {project_hex} retired role {key!r}: {problem};"
                " fix it, then run the converge again"
            )
        assert identity_id is not None and isinstance(name, str) and isinstance(retired_at, int)
        roles.append(RetiredRole(identity_id, name.strip(), retired_at, snapshot))
    return sorted(roles, key=lambda role: (-role.retired_at, role.identity_id))


def _retired_name(name: str, identity_id: str) -> str:
    suffix = f" (retired {identity_id[:8]})"
    return name[: IDENTITY_NAME_MAX_CHARS - len(suffix)].rstrip() + suffix


def plan_retired_rows(
    project_hex: str, roles: Sequence[RetiredRole], rows: Mapping[str, str]
) -> list[tuple[RetiredRole, str]]:
    """The retired roles that become identity rows, each with the name its row gets.

    *rows* are the project's identity rows by id, with their names. An id that already
    has a row keeps that row as an active identity, and its snapshot is dropped. Active
    identities keep their names; a retired role whose name is taken, newest first,
    becomes ``<name> (retired <first 8 hex>)``, cut to fit the name limit.
    """
    taken = {name.casefold() for name in rows.values()} | _LEAD_NAMES
    where = f"Project {project_hex}"
    planned: list[tuple[RetiredRole, str]] = []
    for role in roles:
        if role.identity_id in rows:
            _logger.warning(
                "%s: retired role %s already has a row, which stays active; its snapshot is"
                " dropped",
                where,
                role.identity_id,
            )
            continue
        name = role.name[:IDENTITY_NAME_MAX_CHARS].rstrip()
        if name.casefold() in taken:
            name = _retired_name(role.name, role.identity_id)
            _logger.warning(
                "%s: retired role %s is named %r, which is taken; it becomes %r",
                where,
                role.identity_id,
                role.name,
                name,
            )
        taken.add(name.casefold())
        planned.append((role, name))
    return planned


def converged_config(
    project: dict[str, Any],
    config: dict[str, Any],
    factory: bool,
    *,
    retired: Mapping[str, dict[str, Any]] | None = None,
    router: str | None = None,
) -> dict[str, Any]:
    """*config* without the Lead keys or approvers, and with Factory settings under ``factory``.

    *retired* holds the ``factory.retired_roles`` entries and *router* the checked
    router identity; both are worked out from the identity rows.

    :raises RuntimeError: When the result exceeds :data:`CONFIG_MAX_SERIALIZED_LEN`.
    """
    project_hex = bytes(project["id"]).hex()
    removed = {
        *_MOVED_KEYS,
        *_RESHAPED_KEYS,
        *_DROPPED_KEYS,
        _CHARTER_KEY,
        _LEAD_REMOVED_KEY,
        _APPROVERS_KEY,
        "factory",
    }
    converged = {key: value for key, value in config.items() if key not in removed}
    settings = dict(config["factory"]) if isinstance(config.get("factory"), dict) else {}
    settings.update({key: config[key] for key in _MOVED_KEYS if key in config})
    readers = board_readers(config.get(_BOARD_READERS_KEY), project_hex)[0]
    if readers:
        settings["board_readers"] = readers
    rollover = rollover_settings(config.get(_ROLLOVER_KEY))[0]
    if rollover is not None:
        settings["orchestrator_rollover"] = rollover
    if retired:
        settings["retired_roles"] = dict(retired)
    if router is not None:
        settings["router_identity"] = router
    if project["ticket_stages"] is not None:
        settings["stages"] = open_envelope(project["ticket_stages"])
    if project["mandate"] is not None:
        settings["mandate"] = open_text(
            project["mandate"], max_decoded_bytes=PROJECT_MANDATE_MAX_BYTES
        )
    if factory:
        settings["enabled"] = True
    if settings:
        converged["factory"] = settings
    size = len(json.dumps(converged, separators=(",", ":")))
    if size > CONFIG_MAX_SERIALIZED_LEN:
        raise RuntimeError(
            f"project {project_hex} would hold a {size}-character config, over the"
            f" project store's {CONFIG_MAX_SERIALIZED_LEN}; shorten it, then run the converge"
            " again"
        )
    return converged


def _report_config(project_hex: str, config: dict[str, Any], roles: Sequence[RetiredRole]) -> None:
    """Log what the config rewrite drops or cuts; the backup keeps all of it.

    *roles* are the retired roles recreated as rows.
    """
    where = f"Project {project_hex}"
    dropped_readers = board_readers(config.get(_BOARD_READERS_KEY), project_hex)[1]
    if dropped_readers:
        _logger.warning("%s: dropped %d board readers 5a doesn't accept", where, dropped_readers)
    dropped_rollover = rollover_settings(config.get(_ROLLOVER_KEY))[1]
    if dropped_rollover:
        _logger.warning(
            "%s: dropped orchestrator_rollover keys %s", where, ", ".join(dropped_rollover)
        )
    if _ROLLOVER_KEY in config and rollover_settings(config[_ROLLOVER_KEY])[0] is not None:
        _logger.warning("%s: moved orchestrator_rollover to factory.orchestrator_rollover", where)
    description = config.get("_omnigent_description")
    if description is not None:
        length = len(description) if isinstance(description, str) else len(json.dumps(description))
        _logger.warning("%s: dropped _omnigent_description (%d characters)", where, length)
    if "_omnigent_retired_main_sessions" in config:
        _logger.warning("%s: dropped _omnigent_retired_main_sessions", where)
    for role in roles:
        reason = role.snapshot.get("reason")
        if isinstance(reason, str) and len(reason.strip()) > RETIRE_REASON_MAX_CHARS:
            _logger.warning(
                "%s: retired role %s's reason cut to %d characters",
                where,
                role.identity_id,
                RETIRE_REASON_MAX_CHARS,
            )
        if role.snapshot.get("last_session_id"):
            _logger.warning(
                "%s: retired role %s's last session isn't carried", where, role.identity_id
            )
    retired_by = sum(1 for role in roles if role.snapshot.get("retired_by"))
    if retired_by:
        _logger.warning("%s: retired_by isn't carried (%d retired roles)", where, retired_by)


def _marker(kind: str, project: dict[str, Any]) -> str:
    return f"{kind}:{project['workspace_id']}:{bytes(project['id']).hex()}"


def _marked(step: str) -> bool:
    return _exists(_STEPS, _STEPS.c.step == step)


def _converge_project(project: dict[str, Any]) -> None:
    """Create the Lead, raise approvers' shares to MANAGE, and rewrite the config, at once.

    A project marked done is skipped: redoing it would bring back a Lead its owner
    removed, whose flag the first pass took out of the config.
    """
    if _marked(_marker("project", project)):
        return
    project_hex = bytes(project["id"]).hex()
    config = _decode_config(project["config"])
    stored_charter = config.get(_CHARTER_KEY)
    charter = stored_charter if isinstance(stored_charter, str) else ""
    # Retired roles become rows first, so the router check below sees every row.
    roles = retired_roles(project_hex, config.get(_RETIRED_ROLES_KEY))
    rows = _identity_names(project)
    planned = plan_retired_rows(project_hex, roles, rows)
    for role, name in planned:
        _insert_retired(project, role, name)
    retired = {role.identity_id: role.entry() for role, _ in planned}
    factory = _has_factory_data(project, charter)
    lead_removed = config.get(_LEAD_REMOVED_KEY) is True
    if lead_removed:
        _bind().execute(sa.insert(_STEPS).values(step=_marker("lead_removed", project)))
    elif factory:
        _insert_lead(project, charter)
    ids = {*rows, *retired, *([_LEAD_HEX] if factory and not lead_removed else [])}
    router = _checked_router(project_hex, config.get(_ROUTER_KEY), ids, retired)
    converged = converged_config(project, config, factory, retired=retired, router=router)
    _report_config(project_hex, config, [role for role, _ in planned])
    for user_id in _approvers(config, project["user_id"]):
        if not _grant_manage(project, user_id):
            _logger.warning(
                "Project %s: product approver %s has no share, so none is added",
                project_hex,
                user_id,
            )
    if converged != config:
        stored = (
            compression.encode(json.dumps(converged, separators=(",", ":"))) if converged else None
        )
        projects = _table("projects", "workspace_id", "id", "config")
        _bind().execute(
            sa.update(projects)
            .where(
                projects.c.workspace_id == project["workspace_id"], projects.c.id == project["id"]
            )
            .values(config=stored)
        )
    _bind().execute(sa.insert(_STEPS).values(step=_marker("project", project)))


_PROJECT_COLUMNS = (
    "user_id",
    "config",
    "created_at",
    "main_session_id",
    "orchestrator_session_id",
    "ticket_stages",
    "mandate",
)


def _check_project(project: dict[str, Any]) -> None:
    """Stop before any change unless *project* converges cleanly. Read-only.

    Its stages must pass upstream's rules, its retired roles must be well formed and
    fit the identity cap beside its rows, and its converged config must fit the store.
    """
    project_hex = bytes(project["id"]).hex()
    if project["ticket_stages"] is not None:
        try:
            validate_stages(open_envelope(project["ticket_stages"]))
        except OmnigentError as exc:
            raise RuntimeError(
                f"project {project_hex}'s stages don't meet upstream's rules ({exc});"
                " fix them, then run the converge again"
            ) from exc
    config = _decode_config(project["config"])
    roles = retired_roles(project_hex, config.get(_RETIRED_ROLES_KEY))
    rows = _identity_ids(project)
    recreated = [role for role in roles if role.identity_id not in rows]
    if len(rows) + len(recreated) > IDENTITY_MAX_COUNT:
        raise RuntimeError(
            f"project {project_hex} has {len(rows)} identities and {len(recreated)} retired"
            f" roles to recreate, over upstream's {IDENTITY_MAX_COUNT}; delete some retired"
            " roles (the backup keeps them), then run the converge again"
        )
    converged_config(
        project,
        config,
        factory=True,
        retired={role.identity_id: role.entry() for role in recreated},
        router=router_identity(config.get(_ROUTER_KEY)),
    )


def _check_projects() -> None:
    """Run :func:`_check_project` on every project the converge hasn't finished."""
    started = _inspect().has_table(STEPS_TABLE)
    for projects in _keyset_pages(
        "projects", _PROJECT_COLUMNS, ("workspace_id", "id"), None, PROJECT_BATCH
    ):
        for project in projects:
            if not (started and _marked(_marker("project", project))):
                _check_project(project)


def _converge_projects() -> None:
    for projects in _keyset_pages(
        "projects", _PROJECT_COLUMNS, ("workspace_id", "id"), None, PROJECT_BATCH
    ):
        for project in projects:
            _converge_project(project)
        _checkpoint()


# ── Drift outside the Factory tables ────────────────────────────────────────


@contextmanager
def _batch(table: str) -> Iterator[Any]:
    """``batch_alter_table``, after clearing a scratch copy an interrupted SQLite rebuild left."""
    leftover = f"_alembic_tmp_{table}"
    if _inspect().has_table(leftover):
        if _inspect().has_table(table):
            op.drop_table(leftover)
        else:
            op.rename_table(leftover, table)
    with op.batch_alter_table(table) as batch:
        yield batch


def _checks(table: str) -> set[str]:
    return {check["name"] for check in _inspect().get_check_constraints(table) if check["name"]}


def _columns(table: str) -> set[str]:
    return {column["name"] for column in _inspect().get_columns(table)}


def _port_scheduled_tasks() -> None:
    """Upstream 5ab01aaca219, bf30d7cbda61 and 47d3e8fc3e25, which the branch never had."""
    columns, checks = _columns("scheduled_tasks"), _checks("scheduled_tasks")
    # Drift: catch_up_window_seconds (and ix_scheduled_tasks_catch_up) is dropped when upstream
    # gains or rejects the missed-run catch-up window; project_identity_id when upstream gains
    # or rejects automations that run as a project role. Both are nullable and unmapped upstream.
    with _batch("scheduled_tasks") as batch:
        if "smart_routing" not in columns:
            batch.add_column(sa.Column("smart_routing", sa.SmallInteger(), nullable=True))
        if "ck_scheduled_tasks_smart_routing" not in checks:
            batch.create_check_constraint(
                "ck_scheduled_tasks_smart_routing", "smart_routing IN (1, 2)"
            )
        if "ck_scheduled_tasks_kind" in checks:
            batch.drop_constraint("ck_scheduled_tasks_kind", type_="check")
        if "ck_scheduled_tasks_task_kind" not in checks:
            batch.create_check_constraint("ck_scheduled_tasks_task_kind", "kind IN (1, 2, 3)")
        if "workflow_id" not in columns:
            batch.add_column(sa.Column("workflow_id", Uuid16(), nullable=True))
    if not _inspect().has_index("scheduled_tasks", "ix_scheduled_tasks_kind_scope"):
        op.create_index(
            "ix_scheduled_tasks_kind_scope",
            "scheduled_tasks",
            ["kind", "workspace_id", "user_id", "created_at", "id"],
        )


def _rename_memory_check() -> None:
    """Keep project memory (actor_type 2) and the check that allows it, under upstream's name."""
    checks = _checks("memories")
    with _batch("memories") as batch:
        if "ck_memories_owner_type" in checks:
            batch.drop_constraint("ck_memories_owner_type", type_="check")
        if "ck_memories_actor_type" not in checks:
            batch.create_check_constraint("ck_memories_actor_type", "actor_type IN (1, 2)")


# ── Last step: drop what was copied ─────────────────────────────────────────


def _count(name: str, *where: Any) -> int:
    return (
        _bind()
        .execute(sa.select(sa.func.count()).select_from(sa.table(name)).where(*where))
        .scalar_one()
    )


def _verify_moved_project_data(stale: set[str]) -> None:
    """Stop unless each project's stages, mandate and main session reached their new homes."""
    identities = _table(
        "project_identities", "workspace_id", "project_id", "id", "active_session_id"
    )
    key = ("workspace_id", "id")
    for projects in _keyset_pages(
        "projects", ("config", *sorted(stale)), key, None, PROJECT_BATCH
    ):
        for project in projects:
            settings = _decode_config(project["config"]).get("factory")
            settings = settings if isinstance(settings, dict) else {}
            missing = []
            stages, mandate = project.get("ticket_stages"), project.get("mandate")
            if stages is not None and settings.get("stages") != open_envelope(stages):
                missing.append("factory.stages")
            if mandate is not None and settings.get("mandate") != open_text(
                mandate, max_decoded_bytes=PROJECT_MANDATE_MAX_BYTES
            ):
                missing.append("factory.mandate")
            main = project.get("main_session_id") or project.get("orchestrator_session_id")
            if (
                "main_session_id" in stale
                and main
                and not _marked(_marker("lead_removed", project))
            ):
                lead = (
                    _bind()
                    .execute(
                        sa.select(identities.c.active_session_id).where(
                            identities.c.workspace_id == project["workspace_id"],
                            identities.c.project_id == project["id"],
                            identities.c.id == LEAD_IDENTITY_ID,
                        )
                    )
                    .first()
                )
                if lead is None or lead[0] is None or bytes(lead[0]) != bytes(main):
                    missing.append("a Lead row with its main session")
            if missing:
                raise RuntimeError(
                    f"project {bytes(project['id']).hex()} lacks {', '.join(missing)};"
                    " not dropping the old project columns"
                )


def _recreated_retired_rows() -> int:
    """How many identity rows the converge recreated from retired roles: one per entry."""
    total = 0
    for projects in _keyset_pages(
        "projects", ("config",), ("workspace_id", "id"), None, PROJECT_BATCH
    ):
        for project in projects:
            settings = _decode_config(project["config"]).get("factory")
            retired = settings.get("retired_roles") if isinstance(settings, dict) else None
            total += len(retired) if isinstance(retired, dict) else 0
    return total


def _drop_legacy() -> None:
    """Drop the legacy core tables, links and project columns, once all of it is accounted for."""
    stale = _columns("projects") & {
        "main_session_id",
        "orchestrator_session_id",
        "ticket_stages",
        "mandate",
    }
    if stale:
        _verify_moved_project_data(stale)
    for name in CORE_TABLES:
        legacy = name + LEGACY_SUFFIX
        if not _inspect().has_table(legacy):
            continue
        copied = _count(
            name, *((sa.column("id") != LEAD_IDENTITY_ID,) if name == "project_identities" else ())
        )
        expected = _count(legacy)
        if name == "project_identities":
            expected += _recreated_retired_rows()
        # Approvers add grants, so shares may only grow.
        if copied < expected or (copied != expected and name != "project_shares"):
            raise RuntimeError(
                f"{name} holds {copied} rows but {legacy} has {expected}; not dropping it"
            )
        op.drop_table(legacy)
    if _inspect().has_table("project_ticket_links"):
        op.drop_table("project_ticket_links")
    if stale:
        with _batch("projects") as batch:
            for column in sorted(stale):
                batch.drop_column(column)


def _steps() -> list[tuple[str, Callable[[], None]]]:
    core = [(f"core:{name}", lambda name=name: _converge_core(name)) for name in CORE_TABLES]
    return [
        *core,
        ("beta_tables", _create_beta_tables),
        ("projects", _converge_projects),
        ("scheduled_tasks", _port_scheduled_tasks),
        ("memories", _rename_memory_check),
        ("drop_legacy", _drop_legacy),
    ]


def _preflight() -> None:
    """Read-only checks that stop the converge before it changes anything."""
    started = _inspect().has_table(STEPS_TABLE)
    if not started or not _marked("core:project_shares"):
        _check_share_roles()
    if not started or not _marked("projects"):
        _check_projects()


def upgrade() -> None:
    """Run every step not yet recorded in :data:`STEPS_TABLE`, committing each with its row."""
    _preflight()
    _STEPS.create(_bind(), checkfirst=True)
    _checkpoint()
    for step, run in _steps():
        if _marked(step):
            continue
        run()
        _bind().execute(sa.insert(_STEPS).values(step=step))
        _checkpoint()


# ── Operator entry point ────────────────────────────────────────────────────


def run_converge(url: str, *, echo: Callable[[str], None] = print) -> None:
    """Converge the database at *url* and stamp :data:`UPSTREAM_REVISION`.

    :raises RuntimeError: When the database isn't at :data:`BRANCH_HEAD`, or part-way
        through this converge, or already converged.
    """
    engine = sa.create_engine(url)
    try:
        current = _get_current_db_revision(engine)
        if current == UPSTREAM_REVISION:
            _STEPS.drop(engine, checkfirst=True)
            echo(f"Already converged: the database is at {UPSTREAM_REVISION}.")
            return
        if current not in (BRANCH_HEAD, CONVERGE_REVISION):
            raise RuntimeError(f"expected the branch head {BRANCH_HEAD}, found {current!r}")
        if current == BRANCH_HEAD:
            echo(f"Converging {url} from {BRANCH_HEAD} ...")
            config = _build_alembic_config(url)
            config.set_main_option("path_separator", "os")
            config.set_main_option(
                "version_locations", os.pathsep.join(map(str, (_VERSIONS_DIR, _CONVERGE_DIR)))
            )
            with engine.connect() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, CONVERGE_REVISION)
        with engine.begin() as connection:
            stamped = connection.execute(
                sa.text(
                    "UPDATE alembic_version SET version_num = :upstream"
                    " WHERE version_num = :converge"
                ),
                {"upstream": UPSTREAM_REVISION, "converge": CONVERGE_REVISION},
            )
            if stamped.rowcount != 1:
                raise RuntimeError(
                    f"the converge didn't reach {CONVERGE_REVISION}; nothing stamped"
                )
        _STEPS.drop(engine, checkfirst=True)
        echo(f"Converged and stamped {UPSTREAM_REVISION}. Start the upstream-based build now.")
    finally:
        engine.dispose()
