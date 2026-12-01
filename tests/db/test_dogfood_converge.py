"""The dogfood converge takes a branch-head database to the upstream Factory schema.

Runs on SQLite, and on PostgreSQL when ``OMNIGENT_TEST_DB_URI`` names one, in a
scratch database the test creates and drops. Rows are read back the way the
upstream identity store and share provider read them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from click.testing import CliRunner
from sqlalchemy.orm import Session

from omnigent.db import compression
from omnigent.db import dogfood_converge as converge
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    SqlProjectShare,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketLink,
    SqlProjectTicketRead,
    SqlProjectTicketSession,
)
from omnigent.db.envelope import open_envelope, open_text
from omnigent.db.utils import _build_alembic_config

OWNER, MEMBER, MANAGER = "owner@example.com", "member@example.com", "manager@example.com"
APPROVER, READER = "approver@example.com", "reader@example.com"
BOARD, REMOVED, PLAIN = "a1" * 16, "b2" * 16, "c3" * 16
T1, T2, T3 = "01" * 16, "02" * 16, "03" * 16
REVIEWER, HELPER, SOLO = "e1" * 16, "e2" * 16, "e3" * 16
MAIN_SESSION, WORK_SESSION = "d1" * 16, "d2" * 16
CHARTER, MANDATE = "Keep the board moving.", "Ship weekly."
# Agents: a personal base agent, BOARD's project agent, and two ids with no agent row.
BASE_AGENT, PROJECT_AGENT, MISSING_AGENT, GONE_AGENT = "f0" * 16, "f1" * 16, "f8" * 16, "f9" * 16
OLD_MAIN = "d3" * 16
# More links than a ticket keeps, to ids no ticket holds.
EXTRA_LINKS = [f"{index:02x}" * 16 for index in range(0xC0, 0xC0 + 33)]
# Retired roles: one kept as is, one whose name an active role took, and one whose id
# still has a row (a restore the branch didn't finish).
OLD_ROLE, CLASH = "e9" * 16, "ea" * 16
LEAD = converge.LEAD_IDENTITY_ID.hex()
# The branch's Factory settings in BOARD's top-level config, as upstream gets them.
BRANCH_SETTINGS = {
    "board_readers": [PLAIN, PLAIN, BOARD, "not-an-id", PLAIN.upper()],
    "landing": {"path": "site"},
    "_omnigent_router_identity": "orchestrator",
    "_omnigent_retired_roles": {
        OLD_ROLE: {
            "id": "ff" * 16,
            "name": "Old role",
            "instructions": "Old ways.",
            "agent_id": BASE_AGENT,
            "model": "model-y",
            "scope": {"owns": ["old"]},
            "project_agent_id": None,
            "created_by_session_id": WORK_SESSION,
            "created_at": 90,
            "last_session_id": OLD_MAIN,
            "retired_at": 95,
            "retired_by": "lead",
            "reason": f"  {'r' * 250} ",
        },
        CLASH: {"name": "reviewer", "retired_at": 96},
        REVIEWER: {"name": "Reviewer, before", "retired_at": 97, "reason": "superseded"},
    },
    "orchestrator_rollover": {"enabled": False, "items": 5, "context_ratio": 0.5, "extra": 1},
    "_omnigent_description": "Our board.",
    "_omnigent_retired_main_sessions": [OLD_MAIN],
}
CONVERGED_SETTINGS = {
    "board_readers": [PLAIN],
    "landing": {"path": "site"},
    "router_identity": LEAD,
    "retired_roles": {
        CLASH: {"retired_at": 96, "reason": ""},
        OLD_ROLE: {"retired_at": 95, "reason": "r" * converge.RETIRE_REASON_MAX_CHARS},
    },
    "orchestrator_rollover": {"enabled": False, "items": 5, "context_ratio": 0.5},
}
BOARD_STAGES = {"stages": [{"id": "open", "name": "Open"}]}
REMOVED_STAGES = {"stages": [{"id": "todo", "name": "To do"}]}
BETA_SOURCES = {
    "project_commit_line_stats",
    "project_daily_cost",
    "project_kpi_revisions",
    "project_merged_pr_refreshes",
    "project_merged_prs",
    "project_role_kpi_revisions",
    "project_slack_audit",
    "project_slack_bindings",
    "project_slack_messages",
    "project_slack_outbox",
    "project_slack_threads",
    "project_ticket_reads",
    "project_ticket_stage_move_builds",
    "project_ticket_stage_moves",
    "session_daily_cost",
    "usage_events",
}
_SCRATCH = f"omnigent_converge_{os.environ.get('PYTEST_XDIST_WORKER', 'w0')}"


@pytest.fixture
def database_uri(tmp_path: Path) -> Iterator[str]:
    """A fresh database: SQLite, or a scratch PostgreSQL one when configured."""
    base = os.environ.get("OMNIGENT_TEST_DB_URI", "")
    if not base:
        yield f"sqlite:///{tmp_path / 'dogfood.db'}"
        return
    root = sa.create_engine(base, isolation_level="AUTOCOMMIT")
    if root.dialect.name != "postgresql":
        root.dispose()
        # MySQL can't reach the branch head: c5e1a7d3f9b2 gives a TEXT column a default.
        pytest.skip("the dogfood branch's migrations build only on SQLite and PostgreSQL")
    with root.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{_SCRATCH}"'))
        conn.execute(sa.text(f'CREATE DATABASE "{_SCRATCH}"'))
    try:
        yield re.sub(r"/[^/]*(\?.*)?$", f"/{_SCRATCH}", base)
    finally:
        with root.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{_SCRATCH}" WITH (FORCE)'))
        root.dispose()


def _migrate(uri: str, revision: str) -> None:
    engine = sa.create_engine(uri)
    config = _build_alembic_config(uri)
    try:
        with engine.connect() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, revision)
    finally:
        engine.dispose()


def _config(**values: Any) -> str:
    return json.dumps(values, separators=(",", ":"))


def _seed(
    uri: str,
    *,
    plain_config: str = _config(model="m"),
    plain_stages: dict[str, Any] | None = None,
) -> None:
    """Branch-head rows: a board, a board whose Lead was removed, and a plain project."""
    _migrate(uri, converge.BRANCH_HEAD)
    engine = sa.create_engine(uri)

    def ticket(ticket_id: str, status: int, stage: str | None, created: int) -> SqlProjectTicket:
        return SqlProjectTicket(
            workspace_id=0,
            project_id=BOARD,
            id=ticket_id,
            title=f"Ticket {created}",
            description="",
            status=status,
            stage_id=stage,
            labels=[{"key": "kind", "value": "fix"}],
            plan="retired plan",
            latest_update="",
            comment_count=0,
            next_event_position=3,
            created_at=created,
            updated_at=created,
        )

    def identity(project: str, identity_id: str, name: str, **fields: Any) -> SqlProjectIdentity:
        return SqlProjectIdentity(
            workspace_id=0,
            project_id=project,
            id=identity_id,
            name=name,
            instructions=f"{name} work",
            created_at=200,
            **fields,
        )

    def share(project: str, user: str, role: str) -> SqlProjectShare:
        return SqlProjectShare(
            workspace_id=0,
            project_id=project,
            user_id=user,
            role=role,
            created_at=300,
            created_by=OWNER,
        )

    board_config = _config(
        model="m-default",
        # The member is listed in other capitals; the approver has no share at all.
        product_approvers=[MEMBER.upper(), f" {APPROVER} ", OWNER, " "],
        _omnigent_lead_charter=CHARTER,
        **BRANCH_SETTINGS,
    )
    rows = [
        SqlProject(
            id=BOARD,
            name="Board",
            user_id=OWNER,
            created_at=100,
            config=board_config,
            main_session_id=MAIN_SESSION,
            ticket_stages=BOARD_STAGES,
            mandate=MANDATE,
        ),
        SqlProject(
            id=REMOVED,
            name="No Lead",
            user_id=OWNER,
            created_at=101,
            # Already carries the opt-in, which mustn't make the converge skip it. Its
            # router names the Lead it removed, so it's dropped.
            config=_config(
                _omnigent_lead_removed=True,
                factory={"enabled": True},
                _omnigent_router_identity="orchestrator",
            ),
            main_session_id=OLD_MAIN,
            ticket_stages=REMOVED_STAGES,
        ),
        SqlProject(
            id=PLAIN,
            name="Plain",
            user_id=OWNER,
            created_at=102,
            config=plain_config,
            ticket_stages=plain_stages,
        ),
        ticket(T1, 0, "open", 10),
        ticket(T2, 4, None, 11),
        ticket(T3, 2, "done", 12),
        SqlProjectTicketLink(
            workspace_id=0, project_id=BOARD, ticket_id=T1, related_ticket_id=T2, created_at=20
        ),
        SqlProjectTicketLink(
            workspace_id=0, project_id=BOARD, ticket_id=T1, related_ticket_id=T3, created_at=21
        ),
        *(
            SqlProjectTicketLink(
                workspace_id=0,
                project_id=BOARD,
                ticket_id=T3,
                related_ticket_id=other,
                created_at=60,
            )
            for other in EXTRA_LINKS
        ),
        *(
            SqlProjectTicketEvent(
                workspace_id=0,
                project_id=BOARD,
                ticket_id=T1,
                id=f"{position + 1:02x}" * 16,
                position=position,
                kind=kind,
                user_id=OWNER,
                payload={"n": position},
                created_at=30 + position,
                notification_state=position,
            )
            for position, kind in enumerate((0, 2, 1))
        ),
        SqlProjectTicketSession(
            workspace_id=0,
            project_id=BOARD,
            ticket_id=T1,
            session_id=WORK_SESSION,
            involvement="reviewing",
            created_at=40,
        ),
        SqlProjectTicketRead(
            workspace_id=0,
            project_id=BOARD,
            ticket_id=T1,
            user_id=MEMBER,
            seen_position=1,
            seen_at=50,
        ),
        identity(
            BOARD,
            REVIEWER,
            "Reviewer",
            agent_id=BASE_AGENT,
            model="model-x",
            scope={"owns": ["reviews"]},
            project_agent_id=PROJECT_AGENT,
        ),
        identity(BOARD, HELPER, "Helper", agent_id=BASE_AGENT, project_agent_id=MISSING_AGENT),
        identity(
            REMOVED,
            SOLO,
            "Solo",
            agent_id=GONE_AGENT,
            project_agent_id=PROJECT_AGENT,
            effort="high",
        ),
        share(BOARD, MEMBER, "member"),
        share(BOARD, MANAGER, "manager"),
        share(PLAIN, READER, "member"),
    ]
    with Session(engine) as session:
        session.add_all(rows)
        session.commit()
    memories = sa.table(
        "memories",
        *(
            sa.column(name)
            for name in (
                "workspace_id",
                "actor_type",
                "actor_id",
                "path",
                "content",
                "created_at",
                "updated_at",
            )
        ),
    )
    tasks = sa.table(
        "scheduled_tasks",
        *(
            sa.column(name)
            for name in (
                "id",
                "name",
                "prompt",
                "agent_id",
                "created_at",
                "rrule",
                "catch_up_window_seconds",
                "project_identity_id",
            )
        ),
    )
    agents = sa.table(
        "agents",
        *(sa.column(name) for name in ("id", "created_at", "name", "bundle_location", "kind")),
        sa.column("project_id"),
    )
    with engine.begin() as conn:
        for agent_id, project_id in ((BASE_AGENT, None), (PROJECT_AGENT, BOARD)):
            conn.execute(
                sa.insert(agents).values(
                    id=bytes.fromhex(agent_id),
                    created_at=1,
                    name=f"agent {agent_id[:2]}",
                    bundle_location="bundles/agent",
                    kind=1,
                    project_id=bytes.fromhex(project_id) if project_id else None,
                )
            )
        conn.execute(
            sa.insert(memories).values(
                workspace_id=0,
                actor_type=2,
                actor_id=BOARD,
                path="notes.md",
                content=b"x",
                created_at=1,
                updated_at=1,
            )
        )
        conn.execute(
            sa.insert(tasks).values(
                id=bytes.fromhex("f2" * 16),
                name="Nightly",
                prompt=b"x",
                agent_id=bytes(16),
                created_at=1,
                rrule="FREQ=DAILY",
                catch_up_window_seconds=60,
                project_identity_id=bytes.fromhex(REVIEWER),
            )
        )
    engine.dispose()


# Where the converged schema may differ from upstream b6331f2646e7: whole tables, or
# "<table>.<column|index|check>.<name>". Each leaves when its exit (in the module) lands.
DRIFT = {
    *BETA_SOURCES,
    "projects.column.mandate_proposals",
    "omnigent_conversation_metadata.column.attention_at",
    "omnigent_conversation_metadata.column.attention_pending",
    "omnigent_conversation_metadata.check.ck_conversation_metadata_attention_at_integer",
    "omnigent_conversation_metadata.check.ck_conversation_metadata_attention_pending_boolean",
    "memories.check.ck_memories_actor_type",  # also allows project memory (2)
    "scheduled_tasks.column.catch_up_window_seconds",
    "scheduled_tasks.index.ix_scheduled_tasks_catch_up",
    "scheduled_tasks.column.project_identity_id",
}
# sha256 of _schema_lines for a database migrated by upstream's own chain to b6331f2646e7.
# It hashes reflection output, so it is tied to SQLAlchemy 2.0 and to the PostgreSQL major
# version it was pinned on (16). To regenerate, migrate a fresh database with an upstream
# checkout at that revision (``alembic upgrade b6331f2646e7``), then hash
# ``"\n".join(_schema_lines(sa.inspect(engine)))`` with this file's helper.
UPSTREAM_SCHEMA_SHA256 = {
    "sqlite": "d5a77876a69a1df37f6924f716e6a4503ad33caf72f46ed03b74db31f413a7b2",
    "postgresql": "f61ef0a3ddd9dffd2187ad5c39c50767b4e925bd827d12344f51d186cdac1c21",
}


def _schema_lines(inspector: sa.Inspector) -> list[str]:
    """Every table, column, key, index and check, outside :data:`DRIFT`, one sorted line each."""
    lines = []
    for table in inspector.get_table_names():
        if table in DRIFT:
            continue
        key = inspector.get_pk_constraint(table)
        items = [(f"{table}.pk", f"{key['constrained_columns']} {key['name']}")]
        items += [
            (f"{table}.column.{c['name']}", f"{c['type']} {c['nullable']} {c.get('default')}")
            for c in inspector.get_columns(table)
        ]
        items += [
            (f"{table}.index.{i['name']}", f"{i['column_names']} {i['unique']}")
            for i in inspector.get_indexes(table)
        ]
        items += [
            (f"{table}.unique.{u['name']}", str(u["column_names"]))
            for u in inspector.get_unique_constraints(table)
        ]
        items += [
            (f"{table}.check.{c['name']}", re.sub(r"\s+", "", c["sqltext"]))
            for c in inspector.get_check_constraints(table)
        ]
        lines += [f"{name} {value}" for name, value in items if name not in DRIFT]
    return sorted(lines)


def _rows(conn: sa.Connection, table: str, *columns: str) -> list[dict[str, Any]]:
    source = sa.table(table, *map(sa.column, columns))
    return [dict(row._mapping) for row in conn.execute(sa.select(*source.c))]


def _overrides(stored: bytes | None) -> dict[str, Any]:
    # Upstream ``identity_store._stored_overrides``: NULL inherits everything.
    text = compression.decode(stored)
    return json.loads(text) if text else {}


def _assert_converged(uri: str) -> None:
    engine = sa.create_engine(uri)
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        for name, table in converge.upstream_tables(engine.dialect.name).items():
            assert {c["name"] for c in inspector.get_columns(name)} == set(table.columns.keys())
            assert {i["name"] for i in inspector.get_indexes(name)} == {
                i.name for i in table.indexes
            }
        assert tables.issuperset(BETA_SOURCES)
        assert not {t for t in tables if t.endswith(converge.LEGACY_SUFFIX)}
        assert not tables & {converge.STEPS_TABLE, "project_ticket_links"}
        projects = {c["name"] for c in inspector.get_columns("projects")}
        assert not projects & {
            "main_session_id",
            "orchestrator_session_id",
            "ticket_stages",
            "mandate",
        }
        metadata = {c["name"] for c in inspector.get_columns("omnigent_conversation_metadata")}
        assert {"attention_at", "attention_pending"} <= metadata
        lines = _schema_lines(inspector)
        digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        assert digest == UPSTREAM_SCHEMA_SHA256[engine.dialect.name], "\n".join(lines)
        task_columns = {c["name"] for c in inspector.get_columns("scheduled_tasks")}
        assert {"smart_routing", "workflow_id", "catch_up_window_seconds"} <= task_columns
        assert inspector.has_index("scheduled_tasks", "ix_scheduled_tasks_kind_scope")
        task_checks = {c["name"] for c in inspector.get_check_constraints("scheduled_tasks")}
        assert {"ck_scheduled_tasks_task_kind", "ck_scheduled_tasks_smart_routing"} <= task_checks
        assert "ck_scheduled_tasks_kind" not in task_checks
        memory_checks = {c["name"] for c in inspector.get_check_constraints("memories")}
        assert "ck_memories_actor_type" in memory_checks
        assert "ck_memories_owner_type" not in memory_checks

        with engine.connect() as conn:
            assert conn.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one() == (converge.UPSTREAM_REVISION)
            tickets = {
                row["id"].hex(): row
                for row in _rows(
                    conn, "project_tickets", "id", "title", "stage_id", "related_ids", "tags"
                )
            }
            assert {key: row["stage_id"] for key, row in tickets.items()} == {
                T1: "open",
                T2: "review",
                T3: "done",
            }
            related = tickets[T1]["related_ids"]
            assert [related[i : i + 16].hex() for i in range(0, len(related), 16)] == [T2, T3]
            assert tickets[T2]["related_ids"] == bytes.fromhex(T1)
            assert open_text(tickets[T3]["title"], max_decoded_bytes=1_024) == "Ticket 12"
            assert open_envelope(tickets[T1]["tags"]) == [{"key": "kind", "value": "fix"}]
            events = _rows(
                conn, "project_ticket_events", "position", "kind", "payload", "notification_state"
            )
            assert sorted(
                (
                    e["position"],
                    e["kind"],
                    open_envelope(e["payload"])["n"],
                    e["notification_state"],
                )
                for e in events
            ) == [(0, 0, 0, 0), (1, 2, 1, 1), (2, 1, 2, 2)]
            sessions = _rows(conn, "project_ticket_sessions", "session_id", "involvement")
            assert [
                (s["session_id"].hex(), open_text(s["involvement"], max_decoded_bytes=2_048))
                for s in sessions
            ] == [(WORK_SESSION, "reviewing")]

            identities = {
                (row["project_id"].hex(), row["id"].hex()): row
                for row in _rows(
                    conn,
                    "project_identities",
                    "project_id",
                    "id",
                    "name",
                    "instructions",
                    "session_overrides",
                    "active_session_id",
                    "created_by_session_id",
                    "created_at",
                )
            }
            lead = identities.pop((BOARD, LEAD))
            assert open_text(lead["name"], max_decoded_bytes=1_024) == "Lead"
            assert open_text(lead["instructions"], max_decoded_bytes=16_383) == CHARTER
            assert lead["session_overrides"] is None and lead["created_by_session_id"] is None
            assert lead["active_session_id"] == bytes.fromhex(MAIN_SESSION)
            assert {
                key: _overrides(row["session_overrides"]) for key, row in identities.items()
            } == {
                (BOARD, REVIEWER): {"agent_id": PROJECT_AGENT, "model": "model-x"},
                (BOARD, HELPER): {"agent_id": BASE_AGENT},
                (BOARD, OLD_ROLE): {"agent_id": BASE_AGENT, "model": "model-y"},
                (BOARD, CLASH): {},
                (REMOVED, SOLO): {"effort": "high"},
            }
            # Retired roles are rows again, marked only in config; the row that was
            # already there keeps its name.
            names = {
                key: open_text(row["name"], max_decoded_bytes=1_024)
                for key, row in identities.items()
            }
            assert names[(BOARD, REVIEWER)] == "Reviewer"
            assert names[(BOARD, CLASH)] == f"reviewer (retired {CLASH[:8]})"
            old_role = identities[(BOARD, OLD_ROLE)]
            assert names[(BOARD, OLD_ROLE)] == "Old role"
            assert open_text(old_role["instructions"], max_decoded_bytes=16_383) == "Old ways."
            assert old_role["active_session_id"] is None
            assert old_role["created_by_session_id"] == bytes.fromhex(WORK_SESSION)
            assert (old_role["created_at"], identities[(BOARD, CLASH)]["created_at"]) == (90, 96)

            shares = _rows(conn, "project_shares", "project_id", "user_id", "level", "created_by")
            assert {(s["project_id"].hex(), s["user_id"], s["level"]) for s in shares} == {
                (BOARD, MEMBER, 3),
                (BOARD, MANAGER, 3),
                (PLAIN, READER, 2),
            }
            configs = {
                row["id"].hex(): json.loads(compression.decode(row["config"]) or "{}")
                for row in _rows(conn, "projects", "id", "config")
            }
            assert configs == {
                BOARD: {
                    "model": "m-default",
                    "factory": {
                        "enabled": True,
                        "stages": BOARD_STAGES,
                        "mandate": MANDATE,
                        **CONVERGED_SETTINGS,
                    },
                },
                REMOVED: {"factory": {"enabled": True, "stages": REMOVED_STAGES}},
                PLAIN: {"model": "m"},
            }
            assert len(_rows(conn, "project_ticket_reads", "seen_position")) == 1
            assert [row["actor_type"] for row in _rows(conn, "memories", "actor_type")] == [2]
            assert _rows(
                conn, "scheduled_tasks", "catch_up_window_seconds", "project_identity_id"
            ) == [{"catch_up_window_seconds": 60, "project_identity_id": bytes.fromhex(REVIEWER)}]
    finally:
        engine.dispose()


def test_converge_reaches_the_upstream_shapes_and_reruns_as_a_no_op(
    database_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _seed(database_uri)
    messages: list[str] = []
    # Alembic's env.py reconfigures the root logger, so listen on the module's own.
    logger = logging.getLogger(converge.__name__)
    logger.addHandler(caplog.handler)
    try:
        converge.run_converge(database_uri, echo=messages.append)
    finally:
        logger.removeHandler(caplog.handler)
    board, removed = f"Project {BOARD}", f"Project {REMOVED}"
    assert [r.getMessage() for r in caplog.records] == [
        "Not carried (no upstream column): 3 tickets with a plan, 0 tickets with a"
        " review_summary, 0 tickets with a completion_summary",
        f"{board} ticket {T3} keeps its 32 oldest links; dropped {', '.join(EXTRA_LINKS[31:])}",
        f"{board} identity {REVIEWER}: project agent {PROJECT_AGENT} replaces base agent"
        f" {BASE_AGENT}",
        f"{board} identity {HELPER}: project agent {MISSING_AGENT} doesn't exist; falling back"
        " to the base agent",
        f"{removed} identity {SOLO}: project agent {PROJECT_AGENT} belongs to another project;"
        " falling back to the base agent",
        f"{removed} identity {SOLO}: base agent {GONE_AGENT} doesn't exist; dropped, so it"
        " inherits",
        f"{board}: retired role {REVIEWER} already has a row, which stays active; its snapshot"
        " is dropped",
        f"{board}: retired role {CLASH} is named 'reviewer', which is taken; it becomes"
        f" 'reviewer (retired {CLASH[:8]})'",
        f"{board}: dropped 4 board readers 5a doesn't accept",
        f"{board}: dropped orchestrator_rollover keys extra",
        f"{board}: moved orchestrator_rollover to factory.orchestrator_rollover",
        f"{board}: dropped _omnigent_description (10 characters)",
        f"{board}: dropped _omnigent_retired_main_sessions",
        f"{board}: retired role {OLD_ROLE}'s reason cut to {converge.RETIRE_REASON_MAX_CHARS}"
        " characters",
        f"{board}: retired role {OLD_ROLE}'s last session isn't carried",
        f"{board}: retired_by isn't carried (1 retired roles)",
        f"{board}: product approver {MEMBER.upper()} matches {MEMBER}'s share only by letter"
        " case; raised to MANAGE",
        f"{board}: product approver {APPROVER} has no share, so none is added",
        f"{removed}: dropped the router identity 'orchestrator', which names no identity",
    ]
    _assert_converged(database_uri)

    converge.run_converge(database_uri, echo=messages.append)
    assert messages[-1].startswith("Already converged")
    _assert_converged(database_uri)


# Checkpoints with one-row batches: 1 steps table; 2-5 tickets; 6-9 events; 10-11
# sessions; 12-15 identities; 16-19 shares; 20 beta; 21-22 projects; 23-24 drift; 25 drop.
FAILURES = [
    pytest.param("_ensure_table", 1, False, id="after-the-first-rename"),
    pytest.param("_checkpoint", 3, False, id="mid-ticket-copy"),
    pytest.param("_checkpoint", 8, True, id="after-an-event-batch"),
    pytest.param("_checkpoint", 21, False, id="mid-projects"),
    # After BOARD's retired roles are rows again, before its config is rewritten: the
    # rows roll back with the rest of the project, so the re-run recreates them once.
    pytest.param("_report_config", 1, False, id="after-recreating-retired-rows"),
    pytest.param("_checkpoint", 25, False, id="mid-drop"),
]


@pytest.mark.parametrize(("function", "failing_call", "commit_first"), FAILURES)
def test_a_run_that_fails_part_way_finishes_when_run_again(
    database_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    function: str,
    failing_call: int,
    commit_first: bool,
) -> None:
    _seed(database_uri)
    monkeypatch.setattr(converge, "BATCH_ROWS", 1)
    original: Callable[..., Any] = getattr(converge, function)
    calls: list[int] = []

    def fail_once(*args: Any) -> Any:
        calls.append(1)
        if len(calls) != failing_call:
            return original(*args)
        if commit_first:
            original(*args)
        raise RuntimeError("injected failure")

    monkeypatch.setattr(converge, function, fail_once)
    with pytest.raises(RuntimeError, match="injected failure"):
        converge.run_converge(database_uri, echo=lambda _: None)
    monkeypatch.setattr(converge, function, original)

    converge.run_converge(database_uri, echo=lambda _: None)
    _assert_converged(database_uri)


def _assert_untouched(uri: str) -> None:
    engine = sa.create_engine(uri)
    try:
        tables = set(sa.inspect(engine).get_table_names())
        assert "project_ticket_links" in tables
        assert not {converge.STEPS_TABLE, "project_tickets__branch", "beta_factory_docs"} & tables
    finally:
        engine.dispose()


FILLER = "x" * (converge.CONFIG_MAX_SERIALIZED_LEN - 20)


@pytest.mark.parametrize(
    ("plain_config", "plain_role", "error"),
    [
        pytest.param(
            _config(model="m", landing={"note": FILLER}, board_readers=[BOARD]),
            "member",
            f"project {PLAIN} would hold a .* over the project store's",
            id="oversized-config",
        ),
        pytest.param(
            _config(model="m"),
            "viewer",
            f"project {PLAIN} shares role 'viewer' with {READER}, which has no level",
            id="unknown-share-role",
        ),
        pytest.param(
            _config(_omnigent_retired_roles={"not-an-id": {"name": "x", "retired_at": 1}}),
            "member",
            f"project {PLAIN} retired role 'not-an-id': its key isn't an identity id",
            id="retired-role-bad-key",
        ),
        pytest.param(
            _config(_omnigent_retired_roles={LEAD: {"name": "Lead", "retired_at": 1}}),
            "member",
            f"project {PLAIN} retired role '{LEAD}': it's the Lead",
            id="retired-lead",
        ),
        pytest.param(
            _config(_omnigent_retired_roles={OLD_ROLE: {"retired_at": 1}}),
            "member",
            f"project {PLAIN} retired role '{OLD_ROLE}': it has no name",
            id="retired-role-without-a-name",
        ),
        pytest.param(
            _config(_omnigent_retired_roles={OLD_ROLE: {"name": "x", "retired_at": -1}}),
            "member",
            f"project {PLAIN} retired role '{OLD_ROLE}': its retired_at isn't a non-negative",
            id="retired-role-bad-time",
        ),
        pytest.param(
            _config(
                _omnigent_retired_roles={
                    f"{0x100 + index:032x}": {"name": f"Role {index}", "retired_at": index}
                    for index in range(converge.IDENTITY_MAX_COUNT + 1)
                }
            ),
            "member",
            f"project {PLAIN} has 0 identities and 21 retired roles to recreate, over"
            " upstream's 20",
            id="retired-roles-over-the-cap",
        ),
    ],
)
def test_a_failed_pre_check_stops_the_converge_before_any_change(
    database_uri: str, plain_config: str, plain_role: str, error: str
) -> None:
    _seed(database_uri, plain_config=plain_config)
    engine = sa.create_engine(database_uri)
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE project_shares SET role = :role"), {"role": plain_role})
        conn.execute(
            sa.text("UPDATE project_shares SET role = 'member' WHERE user_id <> :user"),
            {"user": READER},
        )
    engine.dispose()

    with pytest.raises(RuntimeError, match=error):
        converge.run_converge(database_uri, echo=lambda _: None)
    _assert_untouched(database_uri)


def test_the_last_step_keeps_project_columns_whose_data_did_not_move(
    database_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(database_uri)
    original = converge._converge_project

    def skip_board(project: dict[str, Any]) -> None:
        if bytes(project["id"]).hex() != BOARD:
            original(project)

    monkeypatch.setattr(converge, "_converge_project", skip_board)
    with pytest.raises(
        RuntimeError,
        match=f"project {BOARD} lacks factory.stages, factory.mandate, a Lead row with its main"
        " session; not dropping",
    ):
        converge.run_converge(database_uri, echo=lambda _: None)
    engine = sa.create_engine(database_uri)
    try:
        inspector = sa.inspect(engine)
        assert {"ticket_stages", "mandate", "main_session_id"} <= {
            column["name"] for column in inspector.get_columns("projects")
        }
        assert inspector.has_table("project_tickets__branch")
    finally:
        engine.dispose()


def test_the_command_refuses_a_database_at_another_revision(database_uri: str) -> None:
    from omnigent.cli import cli

    _migrate(database_uri, "c9e5a3b7d2f4")
    # Without --yes it asks first; declining changes nothing.
    declined = CliRunner().invoke(cli, ["debug", "dogfood-converge", database_uri], input="n\n")
    assert declined.exit_code == 1 and "can't be undone" in declined.output
    result = CliRunner().invoke(cli, ["debug", "dogfood-converge", database_uri, "--yes"])

    assert result.exit_code == 1
    assert f"expected the branch head {converge.BRANCH_HEAD}" in result.output
    engine = sa.create_engine(database_uri)
    try:
        assert converge.STEPS_TABLE not in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_stages_upstream_refuses_stop_the_converge_before_any_change(database_uri: str) -> None:
    _seed(database_uri, plain_stages={"stages": [{"id": "Not An Id", "name": "Bad"}]})
    with pytest.raises(RuntimeError, match=f"project {PLAIN}'s stages don't meet upstream's"):
        converge.run_converge(database_uri, echo=lambda _: None)
    _assert_untouched(database_uri)


@pytest.mark.parametrize(
    ("value", "kept", "dropped"),
    [
        ([PLAIN, PLAIN, BOARD, "not-an-id", PLAIN.upper()], [PLAIN], 4),
        ([str(uuid.UUID(PLAIN))], [], 1),
        ([f"{index:032x}" for index in range(1, 22)], [f"{i:032x}" for i in range(1, 21)], 1),
        (PLAIN, [], 1),
        (None, [], 0),
    ],
)
def test_board_readers_keep_only_what_5a_accepts(
    value: object, kept: list[str], dropped: int
) -> None:
    assert converge.board_readers(value, BOARD) == (kept, dropped)


@pytest.mark.parametrize(
    ("value", "kept", "dropped"),
    [
        (
            {"enabled": True, "items": 3, "context_ratio": 1},
            {"enabled": True, "items": 3, "context_ratio": 1},
            [],
        ),
        ({"enabled": False}, {"enabled": False}, []),
        (
            {"enabled": "no", "items": True, "context_ratio": 0, "x": 1},
            None,
            ["context_ratio", "enabled", "items", "x"],
        ),
        ("on", None, ["orchestrator_rollover"]),
        (None, None, []),
    ],
)
def test_rollover_settings_keep_the_three_known_keys_when_valid(
    value: object, kept: dict[str, Any] | None, dropped: list[str]
) -> None:
    assert converge.rollover_settings(value) == (kept, dropped)


def test_a_router_stays_only_when_it_names_an_active_identity() -> None:
    ids, retired = {LEAD, REVIEWER, OLD_ROLE}, {OLD_ROLE: {"retired_at": 1, "reason": ""}}
    assert converge.router_identity(" Orchestrator ") == LEAD
    assert converge.router_identity("lead") == LEAD
    assert converge.router_identity(str(uuid.UUID(REVIEWER))) == REVIEWER
    assert converge._checked_router(BOARD, "orchestrator", ids, retired) == LEAD
    assert converge._checked_router(BOARD, REVIEWER, ids, retired) == REVIEWER
    for value in (OLD_ROLE, HELPER, "nobody", 7):
        assert converge._checked_router(BOARD, value, ids, retired) is None
    assert converge._checked_router(BOARD, None, ids, retired) is None


def test_retired_names_that_are_taken_get_a_stable_suffix() -> None:
    long_name = "n" * 70
    roles = converge.retired_roles(
        BOARD,
        {
            OLD_ROLE: {"name": long_name, "retired_at": 5},
            CLASH: {"name": " Orchestrator ", "retired_at": 6},
            HELPER: {"name": "helper", "retired_at": 7},
        },
    )
    assert [role.identity_id for role in roles] == [HELPER, CLASH, OLD_ROLE]
    rows = {REVIEWER: "Reviewer", "e5" * 16: long_name[:60]}
    planned = converge.plan_retired_rows(BOARD, roles, rows)
    assert planned == converge.plan_retired_rows(BOARD, roles, rows)
    names = {role.identity_id: name for role, name in planned}
    assert names == {
        HELPER: "helper",
        CLASH: f"Orchestrator (retired {CLASH[:8]})",
        OLD_ROLE: "n" * (60 - len(f" (retired {OLD_ROLE[:8]})")) + f" (retired {OLD_ROLE[:8]})",
    }
    assert all(len(name) <= converge.IDENTITY_NAME_MAX_CHARS for name in names.values())
