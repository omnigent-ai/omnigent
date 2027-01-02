# Persistence and parser invariants

Standing checks cover the five core SQLAlchemy stores (preferences, conversations,
inbox, scheduled tasks, workflows) and parser and compatibility boundaries.
Registry-based store checks let a new read register its contract.

| File | Registry | What a contract asserts |
| --- | --- | --- |
| `test_db_scale_invariants.py` | `SCALE_CONTRACTS` | The read returns the same rows, with a bounded number of statements, the same SQLite VM-step cost and no unindexed table scan, when 1,450 rows it does not return are added |
| `test_db_cursor_invariants.py` | `CURSOR_CONTRACTS` | Paging with sizes 1, 2 and 3 returns exactly the full read: no duplicate, no skipped row, and a final page without a cursor, including rows tied on the sort timestamp and an empty table |
| `test_db_dialect_invariants.py` | reuses `SCALE_CONTRACTS` | Every store table, index and captured read compiles for SQLite, PostgreSQL and MySQL, and dialect-specific shapes (index hints, cursor predicates, boolean filters) stay as pinned |
| `test_compat_invariants.py` | — | Stored envelope, rollback, protocol version, bounded decode, and revision-bound pagination contracts |
| `test_parser_properties.py` | — | Seeded YAML differential, routing, UUID, and server URL properties |

`db_harness.py` holds the measurement and contract runners; `store_seeds.py`
builds the stores and their rows.

## Running

```sh
uv run pytest tests/invariants
```

The Python suite targets under 10 seconds wall time on SQLite. The schema is
migrated once per worker and copied for each test (`conftest.py`).

With `OMNIGENT_TEST_DB_URI` set to PostgreSQL or MySQL, the cursor and dialect
contracts run against that database. The scale contracts and the split-database
layout skip there, because they read SQLite's VM-step counter and query plans.

## What the SQLite checks prove

`measure_sqlite_operation` counts SQLite virtual-machine steps with a progress
handler and reads `EXPLAIN QUERY PLAN` for every `SELECT`. A read whose step
count grows with unrelated rows examines those rows, whatever its `LIMIT` says.
`test_harness_catches_a_scan_hidden_behind_limit` runs one query with and
without a serving index to show that the harness passes the first and fails the
second.

They do not prove that another database behaves the same way:

- PostgreSQL and MySQL choose plans from their own statistics, and may ignore an
  index SQLite uses, or need a hint SQLite does not.
- Stores branch on the dialect (cursor predicates, sort columns, tiebreakers).
  A statement captured on SQLite and recompiled for MySQL shows the SQLite
  branch in MySQL syntax, not the statement MySQL would receive.
- Step counts vary by a few dozen between pooled connections, so the budget
  (`VM_STEP_JITTER`) detects per-row costs, not small constant changes.

Real PostgreSQL and MySQL CI remains the check for those databases.

## Registering a scale contract

Add an entry to `SCALE_CONTRACTS`. `seed_noise(store, start, count)` writes rows
the read must not return, numbered from `start`.

```python
(
    DbScaleContract(
        name="inbox.count_unread",
        setup_store=seeds.inbox_store,
        seed_target=lambda store: seeds.add_inbox_items(
            store, _TARGET_TIMES, statuses=("unread",)
        ),
        seed_noise=seeds.add_inbox_noise,
        operation=lambda store: store.count_unread(seeds.OWNER, limit=3),
        max_selects=1,
        max_vm_step_growth=VM_STEP_JITTER,
    ),
)
```

Optional fields: `required_plan_substrings` and `forbidden_plan_substrings` pin
plan text, `engines` names the engines to measure when the store has more than
one, and `small_noise` / `large_noise` change the two sizes.

## Registering a cursor contract

Add an entry to `CURSOR_CONTRACTS`. `fetch_page(store, cursor, page_size)`
returns `(keys, next_cursor)`; `None` is both the first cursor and the end.

```python
(
    CursorPaginationContract(
        name="scheduled_task.list_for_agent",
        setup_store=seeds.scheduled_task_store,
        seed=lambda store: sorted(seeds.add_tasks(store, TIED_TIMES)),
        full_list=lambda store: _agent_task_page(store, None, _ALL)[0],
        fetch_page=_agent_task_page,
    ),
)
```

`seed` returns the keys in the order the read must return them. Set
`seed_is_ordered=False` when the order depends on the database, and
`fetch_page_backward` when the read can also be walked in the opposite order.
