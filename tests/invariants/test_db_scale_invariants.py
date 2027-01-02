"""Store reads must not cost more when rows they do not return are added."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from tests.invariants import store_seeds as seeds
from tests.invariants.db_harness import (
    DbScaleContract,
    assert_scale_contract,
    full_table_scans,
    measure_sqlite_operation,
    run_scale_contract,
    scale_violations,
)

NOW = seeds.BASE_TIME + 500
# A pooled connection that first sees a table spends a few dozen VM steps loading
# its schema, so equal work varies by about 50 steps. A scan of the 1,450 added
# rows costs thousands.
VM_STEP_JITTER = 150
_TARGET_TIMES = [seeds.BASE_TIME + index for index in range(6)]


def _seed_preferences(store: Any) -> None:
    seeds.add_preferences(store, 5)


def _seed_conversations(store: Any) -> None:
    store.target_ids = seeds.add_conversations(store, _TARGET_TIMES)


def _seed_agent_conversations(store: Any) -> None:
    created = store.create_session_with_agent(
        agent_id=seeds.row_id(11, 0),
        agent_name="scale-agent",
        agent_bundle_location="bundles/scale-agent",
        agent_description=None,
    )
    store.target_ids = [
        created.conversation.id,
        *seeds.add_conversations(store, _TARGET_TIMES, agent_id=seeds.row_id(11, 0)),
    ]


def _conversation_noise(store: Any, start: int, count: int) -> None:
    seeds.add_conversation_noise(store, start, count, like=store.target_ids[0])


def _seed_items(store: Any) -> None:
    store.conversation_id = store.create_conversation(title="target").id
    store.item_ids = seeds.add_items(store, store.conversation_id, 6)


def _item_noise(store: Any, start: int, count: int) -> None:
    seeds.add_item_noise(store, start, count, like=store.item_ids[0])


def _seed_inbox(store: Any) -> None:
    seeds.add_inbox_items(store, _TARGET_TIMES, statuses=("unread", "read"))


def _seed_owner_tasks(store: Any) -> None:
    seeds.add_tasks(store, _TARGET_TIMES)


def _seed_due_tasks(store: Any) -> None:
    seeds.add_tasks(store, _TARGET_TIMES, next_run_at=NOW - 100)


def _seed_sparse_due_tasks(store: Any) -> None:
    seeds.add_tasks(store, _TARGET_TIMES[:1], next_run_at=NOW - 100)


def _due_task_noise(store: Any, start: int, count: int) -> None:
    seeds.add_due_task_noise(store, start, count, now=NOW)


def _seed_workflows(store: Any) -> None:
    seeds.add_workflows(store, [f"flow-{index}" for index in range(5)])


def _workflow_noise(store: Any, start: int, count: int) -> None:
    seeds.add_workflow_noise(store, start, count, like="flow-0")


def _workflow_engines(store: Any) -> list[sa.Engine]:
    return [seeds.workflow_engine(store)]


SCALE_CONTRACTS = [
    DbScaleContract(
        name="preference.read",
        setup_store=seeds.preference_store,
        seed_target=_seed_preferences,
        seed_noise=seeds.add_preference_noise,
        operation=lambda store: store.read(user_id=seeds.OWNER, limit=2),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
        required_plan_substrings=("key>? AND key<?",),
    ),
    DbScaleContract(
        name="conversation.list_conversations.active",
        setup_store=seeds.conversation_store,
        seed_target=_seed_conversations,
        seed_noise=_conversation_noise,
        operation=lambda store: store.list_conversations(limit=3, sort_by="updated_at"),
        max_selects=4,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=seeds.conversation_engines,
    ),
    DbScaleContract(
        name="conversation.list_conversations.agent_name",
        setup_store=seeds.conversation_store,
        seed_target=_seed_agent_conversations,
        seed_noise=_conversation_noise,
        operation=lambda store: store.list_conversations(
            limit=3, sort_by="updated_at", agent_name="scale-agent"
        ),
        max_selects=5,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=seeds.conversation_engines,
    ),
    DbScaleContract(
        name="conversation.list_conversations.split_db",
        setup_store=seeds.split_conversation_store,
        seed_target=_seed_conversations,
        seed_noise=_conversation_noise,
        operation=lambda store: store.list_conversations(limit=3, sort_by="updated_at"),
        max_selects=4,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=seeds.conversation_engines,
    ),
    DbScaleContract(
        name="conversation.list_items",
        setup_store=seeds.conversation_store,
        seed_target=_seed_items,
        seed_noise=_item_noise,
        operation=lambda store: store.list_items(store.conversation_id, limit=3),
        max_selects=2,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=seeds.conversation_engines,
    ),
    DbScaleContract(
        name="inbox.list_for_user",
        setup_store=seeds.inbox_store,
        seed_target=_seed_inbox,
        seed_noise=seeds.add_inbox_noise,
        operation=lambda store: store.list_for_user(
            seeds.OWNER, statuses=frozenset({"unread", "read"}), limit=3
        ),
        max_selects=2,
        max_vm_step_growth=VM_STEP_JITTER,
    ),
    DbScaleContract(
        name="scheduled_task.list_owner_page",
        setup_store=seeds.scheduled_task_store,
        seed_target=_seed_owner_tasks,
        seed_noise=seeds.add_owner_task_noise,
        operation=lambda store: store.list_owner_page(seeds.OWNER, limit=3),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
    ),
    DbScaleContract(
        name="scheduled_task.list_due_tasks",
        setup_store=seeds.scheduled_task_store,
        seed_target=_seed_due_tasks,
        seed_noise=_due_task_noise,
        operation=lambda store: store.list_due_tasks(NOW, limit=3),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
    ),
    DbScaleContract(
        name="scheduled_task.list_due_tasks.sparse_due",
        setup_store=seeds.scheduled_task_store,
        seed_target=_seed_sparse_due_tasks,
        seed_noise=_due_task_noise,
        operation=lambda store: store.list_due_tasks(NOW, limit=3),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
        required_plan_substrings=("next_run_at<?",),
    ),
    DbScaleContract(
        name="workflow.list_page",
        setup_store=seeds.workflow_store,
        seed_target=_seed_workflows,
        seed_noise=_workflow_noise,
        operation=lambda store: store.list_page(user_id=seeds.OWNER, limit=3),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=_workflow_engines,
    ),
]


@pytest.mark.parametrize("contract", SCALE_CONTRACTS, ids=lambda contract: contract.name)
def test_read_cost_ignores_unrelated_rows(
    contract: DbScaleContract, db_uri: str, record_property: pytest.RecordProperty
) -> None:
    outcome = assert_scale_contract(contract, db_uri)
    record_property("vm_steps_baseline", outcome.baseline.vm_steps)
    record_property("vm_steps_scaled", outcome.scaled.vm_steps)
    record_property("selects", outcome.scaled.select_count)


def test_sparse_due_contract_detects_unindexed_range(
    db_uri: str, record_property: pytest.RecordProperty
) -> None:
    store = seeds.scheduled_task_store(db_uri)
    if store._engine.dialect.name != "sqlite":
        pytest.skip("SQLite VM-step and plan checks apply only to SQLite")
    _seed_sparse_due_tasks(store)
    _due_task_noise(store, 0, 50)

    def mutate_range(
        _connection: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: Any
    ) -> tuple[str, Any]:
        return statement.replace(
            "scheduled_tasks.next_run_at <= ?", "scheduled_tasks.next_run_at + 0 <= ?"
        ), parameters

    sa.event.listen(store._engine, "before_cursor_execute", mutate_range, retval=True)
    try:
        store.list_due_tasks(NOW, limit=3)
        baseline = measure_sqlite_operation(
            store._engine, lambda: store.list_due_tasks(NOW, limit=3)
        )
        _due_task_noise(store, 50, 1450)
        scaled = measure_sqlite_operation(
            store._engine, lambda: store.list_due_tasks(NOW, limit=3)
        )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", mutate_range)
    record_property("mutant_vm_steps_baseline", baseline.vm_steps)
    record_property("mutant_vm_steps_scaled", scaled.vm_steps)
    assert baseline.result == scaled.result and len(scaled.result) == 1
    assert scaled.vm_steps - baseline.vm_steps > VM_STEP_JITTER
    assert not any("next_run_at<?" in detail for detail in scaled.plans)


def test_registry_covers_each_core_store() -> None:
    covered = {contract.name.split(".")[0] for contract in SCALE_CONTRACTS}
    assert covered == {"preference", "conversation", "inbox", "scheduled_task", "workflow"}
    names = [contract.name for contract in SCALE_CONTRACTS]
    assert len(set(names)) == len(names)


_SYNTHETIC = sa.Table(
    "synthetic_events",
    sa.MetaData(),
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("owner", sa.String(32), nullable=False),
    sa.Column("payload", sa.String(32), nullable=False),
)
_SYNTHETIC_PAGE = (
    sa.select(_SYNTHETIC.c.id)
    .where(_SYNTHETIC.c.owner == seeds.OWNER)
    .order_by(_SYNTHETIC.c.payload)
    .limit(3)
)


def _synthetic_contract(*, indexed: bool) -> DbScaleContract:
    """A page over one owner's rows, with or without an index that serves it."""

    def setup(db_uri: str) -> sa.Engine:
        engine = sa.create_engine(db_uri)
        _SYNTHETIC.create(engine)
        if indexed:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE INDEX ix_synthetic_owner ON synthetic_events (owner, payload)"
                )
        return engine

    def insert(engine: sa.Engine, owner: str, start: int, count: int) -> None:
        with engine.begin() as connection:
            connection.execute(
                sa.insert(_SYNTHETIC),
                [
                    {"id": index, "owner": owner, "payload": f"{index:08d}"}
                    for index in range(start, start + count)
                ],
            )

    def read(engine: sa.Engine) -> list[int]:
        with engine.connect() as connection:
            return list(connection.execute(_SYNTHETIC_PAGE).scalars())

    return DbScaleContract(
        name=f"synthetic.{'indexed' if indexed else 'unindexed'}",
        setup_store=setup,
        seed_target=lambda engine: insert(engine, seeds.OWNER, 1_000_000, 5),
        seed_noise=lambda engine, start, count: insert(engine, seeds.OTHER_OWNER, start, count),
        operation=read,
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
        engines=lambda engine: [engine],
        plan_tables=("synthetic_events",),
    )


def test_harness_catches_a_scan_hidden_behind_limit(tmp_path: Path) -> None:
    """The same three-row page passes with a serving index and fails without one."""
    indexed = _synthetic_contract(indexed=True)
    outcome = run_scale_contract(indexed, f"sqlite:///{tmp_path / 'indexed.db'}")
    assert scale_violations(indexed, outcome) == []
    assert outcome.scaled.result == [1_000_000, 1_000_001, 1_000_002]

    unindexed = _synthetic_contract(indexed=False)
    outcome = run_scale_contract(unindexed, f"sqlite:///{tmp_path / 'unindexed.db'}")
    problems = scale_violations(unindexed, outcome)
    assert outcome.scaled.result == [1_000_000, 1_000_001, 1_000_002]
    assert outcome.vm_step_growth > 1450, outcome
    assert any("VM steps grew" in problem for problem in problems), problems
    assert any("full table scan: SCAN synthetic_events" in problem for problem in problems)


def test_harness_counts_repeated_reads_and_removes_its_listeners(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'reads.db'}")
    _SYNTHETIC.create(engine)

    def one_read_per_row() -> int:
        with engine.connect() as connection:
            for row_id in range(4):
                connection.execute(sa.select(_SYNTHETIC.c.id).where(_SYNTHETIC.c.id == row_id))
        return 4

    def failing_read() -> None:
        one_read_per_row()
        raise LookupError("the operation failed")

    listeners = len(list(engine.dispatch.before_cursor_execute))
    measured = measure_sqlite_operation(engine, one_read_per_row)
    assert (measured.select_count, measured.result) == (4, 4)
    assert len(measured.plans) == 4
    assert not full_table_scans(measured.plans, ["synthetic_events"])
    assert measured.vm_steps > 0
    with pytest.raises(LookupError):
        measure_sqlite_operation(engine, failing_read)
    assert len(list(engine.dispatch.before_cursor_execute)) == listeners
    idle = measure_sqlite_operation(engine, lambda: None)
    assert (idle.statements, idle.vm_steps) == ([], 0)
