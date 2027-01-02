# Pending inputs in their own table (design proposal)

Status: proposal, not scheduled. Nothing here changes the schema yet.

A pending input is a message saved for a session and not yet delivered: a
startup prompt waiting for its sandbox, a message queued behind a running
turn, a scheduled-task prompt, or an automatic update. Today each one is a row
in `conversation_items`, marked by `response_id = "pending_input"`. This
document describes how those rows are written and read, proposes a small
`pending_inputs` table that indexes them, and recommends when (and whether) to
build it.

## Motivation

`conversation_items` holds every transcript item and is the largest table.
Pending inputs are a tiny, short-lived subset of it, but every question about
them ("does this session have undelivered input?", "which of these sessions
do?", "claim this input") is answered by reading that table:

- The recovery workers find sessions with work through one batched probe per
  page of sessions. The probe runs `conversation_id IN (...) AND response_id
  = "pending_input" AND status IN (in_progress, incomplete)` on
  `ix_conversation_items_response_id`.
- `list_pending_inputs_page` decodes every payload, even when the caller
  (`has_undelivered`, `accepts`, the scheduled outcome check) only needs each
  row's status.
- `created_at` is part of the item primary key so that a deployment can
  partition `conversation_items` by it. On such a deployment, secondary-index
  lookups that don't name `created_at` probe every partition. That covers the
  discovery probe and the pending page above. It also covers a
  `transition_pending_input` call that doesn't pass `created_at`.

The workers already ask far less often than they used to. The host worker
reads only sessions with startup work, the runner worker makes one batched
pass per connection, and claims match the item's full primary key. This
proposal covers what remains: the discovery probe still reads the large
table, across every partition where it is partitioned.

## Impact

Today, finding out which of a host's or runner's sessions have pending input
means probing `conversation_items`, the largest table. On a deployment that
partitions it by `created_at`, every probe touches every partition. Each host
worker issues one probe per 500-session window on every pass, which runs every
0.25 s while busy and backs off to every 30 s when idle. Each runner
connection issues one probe per 32 sessions. The cost follows the number of
sessions and partitions, not the number of pending inputs. A dedicated
`pending_inputs` table turns the probe into an index lookup on a table that
holds only pending inputs. Its cost depends only on how many inputs are
pending, which is usually zero.

## Current data flow

All pending rows are written by `SqlAlchemyConversationStore`. The server
reaches them through `ManagedStartupInputs` in
`omnigent/server/startup_inputs.py`.

### States

Pending rows reuse the item status column (`ITEM_STATUS` in
`omnigent/db/enum_codecs.py`):

| Status | Meaning |
| --- | --- |
| `in_progress` (2) | Queued, not yet sent. |
| `incomplete` (3) | Submitted to the harness, waiting for its transcript receipt. Holds back later inputs. |
| `failed` (4) | Not delivered. Shown as an undelivered bubble until retried or cancelled. Doesn't hold back later inputs. |

The `omnigent.startup` label (`STARTUP_LABEL`: `pending`, `ready`,
`cancelled`, `failed`, `withdrawn`) records the session's startup state next
to the rows. A session holds at most `MAX_PENDING_INPUTS` (100) pending rows.

### Enqueue

`ManagedStartupInputs.enqueue` builds a `NewConversationItem` with
`response_id = "pending_input"` and `status = "in_progress"`. Its stable id is
derived from the session for a create's first input, or taken from the
client's `stable_id`. It then calls `ConversationStore.append`. The callers
are session create (`routes_core.py`), message POSTs that must wait
(`routes_events.py`), scheduled fires (`scheduled/fire.py`), `deliver_turn`,
and the catch-up note.

Inside the append transaction (`append` → `write`, under
`_lock_conversation`):

1. The stable-id probe deduplicates a retried enqueue.
2. When the batch adds pending rows, it counts existing pending rows through
   the response-id index and refuses more than `MAX_PENDING_INPUTS`.
3. The row is inserted at the next position, like any other item.

After the append commits, `enqueue` writes the startup label in a separate
transaction: `pending` for a first input, or `ready` if no label is present. A
crash between the two commits leaves a pending row with no label. Today's
discovery probes still find it, because they read the items themselves.

### Recovery workers

Three loops look for pending input:

- **Host worker** (`host_changed`, gated by `host_saved_input_scan`): one task
  per managed host connected to this replica. Each pass pages the host with
  `list_host_startup_work_page`, up to 500 sessions per page in three
  queries:
  - the window of session ids and runner ids from the metadata table
  - one pending-items probe on `conversation_items` for the window
  - one read of the window's startup and catch-up labels

  Only sessions with a move claim, a startup label, waiting items or an
  unreported catch-up count get `_recover_session`, which reads the
  conversation and its pending inputs. A pass over an idle host costs three
  SQL statements per 500 sessions. The delay between passes starts at 0.25 s and
  doubles to 30 s while idle. The first pass starts as soon as the host
  connects.
- **Runner worker** (`runner_changed`, gated by `saved_message_delivery`):
  one pass per runner connection, started after a random 0 to 1 s delay.
  Each page of 32 sessions makes three store calls and five SQL statements:
  - `list_runner_session_statuses` (one statement)
  - one batched `get_conversations` with the startup and catch-up labels
    (conversation rows, labels and metadata: three statements)
  - one `sessions_with_pending_inputs` probe (one statement)

  Sessions with waiting inputs are restored and delivered. Sessions with a
  catch-up count are caught up. The pass ends after the last page.
- **Factory idle drain** (`drain_factory_idle_once`): every 15 s, at most 200
  idle sessions per query through `sessions_with_pending_inputs`.

Request paths read pending rows one session at a time with
`list_pending_inputs`:
- `accepts` → `has_undelivered` when a message arrives at a session with a
  startup label
- `snapshot` on a session load
- the host session recovery check in `host_session_recovery.py`
- the scheduled outcome check in `scheduled/fire.py`

### Delivery and claim

`_recover_session` (host) or `_drain` (any other reachable session) takes the
head: the first row that isn't `failed`. If it is `in_progress`, `_deliver`
dispatches it. The dispatcher calls `StartupInputContext.claim`, which runs
`transition_pending_input(expected="in_progress", status="incomplete")`. The
transition locks the conversation, then runs one conditional `UPDATE` (or a
`DELETE` for `status=None`) that matches the item's status and, when the
caller passes `created_at`, its full primary key. Only the caller whose write
changes a row submits, so two replicas can't deliver the same input. The lock
orders the transition against appends and settlement. Every caller passes
`created_at` except `_expire_unconfirmed`.

### Receipts

A submitted input is settled by the item that replaces it:

- For a native harness, the transcript forwarder mirrors the user message.
  `_persist_external_conversation_item` (`routes/_sessions/orchestration.py`)
  matches it to the in-memory entry (`omnigent/runtime/pending_inputs.py`) and
  appends it with `replaces_pending_id`.
- For an SDK harness, the dispatch path appends the user message or skill
  item with `replaces_pending_id` (`routes/_sessions/helpers.py`).
- For a native overlay with no transcript echo, `_deliver_scoped` appends a
  `startup_command` receipt.

In the append transaction, a replacement deletes the pending row and inserts
the real item at the same `position` and `created_at`. The transcript order
doesn't change. The append then wakes the host worker so the next input can
go.

`_watch_receipt` arms a 600 s in-memory deadline (`_RECEIPT_TIMEOUT_S`). If no
receipt arrives, `_expire_unconfirmed` moves `incomplete` to `failed`, or
deletes the row (`status=None`) when the startup label is `cancelled`, so a
Stop leaves no undelivered bubble behind. After a
restart, `restore_pending_inputs` rebuilds the in-memory receipt matching from
`incomplete` rows without submitting them again.

### Settle, cancel, fail, retry, drop

- `settle_pending_inputs` (via `_finish`) locks the conversation, reads all
  pending rows, deletes the startup label when none remain, and sets it to
  `ready` or `cancelled` otherwise. With `cancel=True` (Stop), it also
  deletes unsent rows and keeps submitted ones for their receipts.
- `record_launch_failure` and `release_held_inputs` set the label, then move
  each `in_progress` row to `failed` with one transition per row.
- `retry` moves `failed` rows back to `in_progress`. `drop_unclaimed` and
  `_expire_automatic` delete `in_progress` rows (`status=None`).
- `delete_conversation` deletes the subtree's items, pending rows included.
  Forks and `list_items` exclude pending rows (`response_id !=
  "pending_input"`).

All of these writes go through four store methods: `append`,
`transition_pending_input`, `settle_pending_inputs` and
`delete_conversation`. That single choke point is what makes a separate index
practical.

## Proposal

### Table

A new table under `ConversationBase.metadata`. It sits in the same database as
`conversation_items`, so it can join the item's transaction.

```text
pending_inputs
  workspace_id     BIGINT    NOT NULL  PK
  conversation_id  UUID16    NOT NULL  PK
  item_id          UUID16    NOT NULL  PK   -- conversation_items.id
  item_created_at  INTEGER   NOT NULL       -- completes the item's primary key
  status           SMALLINT  NOT NULL       -- ITEM_STATUS: 2, 3 or 4
  updated_at       INTEGER   NOT NULL

  CHECK (status IN (2, 3, 4))
  INDEX ix_pending_inputs_status_conversation (workspace_id, status, conversation_id, item_id)
```

Design choices:

- **One secondary index.** The status index serves the discovery probe and
  ends with the full primary key, as `docs/DATABASE_BEST_PRACTICES.md`
  requires. There is no per-conversation ordered index, because ordered
  reads of a conversation's inputs stay on `conversation_items` (see "Reads
  after cutover"). The primary key already serves per-conversation lookups.
- **The table is an index, not a copy of the payload.** The payload, position
  and transcript placement stay on the item row. Undelivered bubbles are
  placed by neighbouring items (`_neighbor_item_ids` pages `list_items` around
  the pending item's position), and a receipt takes over the pending row's
  position. Moving payloads out would change both, as well as fork and
  delete. Each index row is a few dozen bytes.
- **`item_created_at`** lets every follow-up item read or write use the full
  item primary key. On a partitioned deployment that touches one partition.
- **No `host_id` or `runner_id`.** The session's binding lives in the
  metadata tables, which may sit on a different database from the conversation
  tables. Copying it here would mean keeping two databases consistent on
  every move and rebind. Workers keep paging sessions by binding and probe
  this table for the page.
- **Not partitioned.** Rows are deleted when their input settles. The table
  holds at most 100 rows per session, `failed` rows included, which matches
  what `conversation_items` holds today.
- **No foreign key.** This follows `conversation_items`: deletes are
  explicit, in the same transaction.

### Ownership of writes

Only `SqlAlchemyConversationStore` writes the table, inside the transactions
that already write the pending item rows. Server modules keep calling the
existing store methods and never touch the table. A store subclass that
overrides `append` or the transition methods must call the base
implementation. The implementation adds a store-level test that checks every
write path against that rule (see Testing).

The item row stays authoritative for an input's status, in every rollout
step and after it. Every compare-and-set checks the item. The index row
mirrors the result in the same transaction and is used only to find work,
never to decide a claim. A stale or missing index row can therefore make a
worker visit a session for nothing, or later than it should. It can't make an
input deliver twice.

Lock order is the same for every writer: conversation row(s)
(`_lock_conversation`), then item rows, then index rows. Two paths need a
change to follow it:

- `delete_conversation` today deletes the subtree's items before it deletes,
  and so locks, their conversation rows. A transition locks the conversation
  first and then the item, so the two can already wait on each other. With
  index writes on, deletion first locks the subtree's conversation rows,
  sorted by id. It then deletes items, index rows, labels and conversations,
  in that order. The locking read takes sorted chunks of at most 500 ids,
  following `docs/DATABASE_BEST_PRACTICES.md`. Every other writer locks a
  single conversation, so sorted locking can't form a cycle with them. The transaction already deletes
  those same conversation rows today, so it touches no extra conversations.
  The added index rows are at most `MAX_PENDING_INPUTS` per conversation.
  Bounding a large subtree delete in batches is an existing concern of
  `delete_conversation`, outside this proposal.
- The reconcile job (below) locks the conversation before it touches either
  table.

| Operation | Today, in one transaction | Added to the same transaction |
| --- | --- | --- |
| `append` with new pending items | Insert items | Insert index rows in the same `executemany` batch. The cap check keeps counting items. |
| `append` with `replaces_pending_id` | Delete the pending item, insert its replacement | Delete the index row |
| `transition_pending_input` | Lock, then a conditional item `UPDATE` or `DELETE` on status and, when given, the full primary key | On a changed row, upsert the index row with the new status, or delete it for `status=None`. A caller without `created_at` reads it from the index row under the lock, so its item write also names the full primary key. |
| `settle_pending_inputs` | Lock, read items, delete unsent items when cancelling, write the label | Unchanged item read, which decides the result. Delete the index rows of deleted items and of any orphans. |
| `delete_conversation` | Delete the subtree's items | Delete the subtree's index rows |

The startup label isn't moved into this table. The label's states belong to
the session (for example `withdrawn` with no rows left), and `settle` already
writes it in the same transaction as the rows it reads.

### Reads after cutover

The index answers only "which sessions might have work":

| Caller | Today | With the index |
| --- | --- | --- |
| Host worker page (`list_host_startup_work_page`) | Pending-items probe on `conversation_items` for the window | Probe on `ix_pending_inputs_status_conversation` for the window, combined with the window's startup and catch-up labels as today |

`sessions_with_pending_inputs` keeps reading items, so the runner pass and
the factory idle drain are unchanged. The runner pass runs once per
connection rather than on a timer, so it isn't the steady load. Keeping it on
items also means sessions without a managed host keep today's coverage
exactly, with no sweep. The host page already includes every session with a
startup label, so the index adds no extra visits there.

The index probe is bounded in three ways:
- It filters on the status-leading index for `in_progress` and `incomplete`,
  so it reads only waiting rows. `append` caps those at `MAX_PENDING_INPUTS`
  per session.
- It returns at most one row per session id.
- It runs one query per status with at most 500 session ids, or one query
  for both statuses with at most 250 ids, because the status and id lists
  multiply.

A host window of 500 sessions is probed in two chunks.

On the host page, combining the index with the startup label keeps today's coverage for every
input whose writer also wrote its label. That covers every input from a
server that writes the index, and every input from an older server except
one: an older server that crashes after committing the item and before
writing its label leaves an input with neither an index row nor a label.
Today's probe finds it on the next pass. With the index it waits for the
item sweep in rollout step 4, up to its interval. Claims stay item-based, so
this delays that input but never delivers it twice. The window is two
adjacent commits on one server, so it needs a crash between them.

These stay item reads, because they need the payloads or a missing row there
would drop an input:

- `list_pending_inputs_page` (delivery, snapshot, retry, cancel).
- `has_undelivered`, `accepts` and the scheduled outcome check. These move to
  a new `pending_input_states` read of `id`, `status` and `created_at` from
  items, without payloads.
- The cap check in `append`.

`ConversationStore` gains `pending_input_states` with a default built on
`list_pending_inputs`, so other stores keep working.

### Simpler recovery workers

The workers keep their structure. What changes is where their discovery
probe reads:

- **Host worker.** The pending-items probe in `list_host_startup_work_page`
  reads the index instead of `conversation_items`. A pass over an idle host
  costs four SQL statements per 500 sessions instead of three, because of
  the two probe chunks. The probe touches only waiting index rows, never
  every partition of the item table.
- **Runner worker and factory idle drain.** Unchanged (see "Reads after
  cutover"). They could move to the index in a later step once the host
  worker's switch has proved out.
- **Status checks.** `pending_input_states` stops the request-path checks
  from decoding payloads. It is an item read and doesn't need the table (see
  Recommendation).

A workspace-wide "sessions with deliverable input" read is out of scope. Like
any list, it would need a `LIMIT` and a keyset cursor per status.

## Bursty recovery after reconnects

Each recovery worker starts when its connection arrives. `host_changed` runs
from the host-connect callback, and `runner_changed` from the runner-connect
callback in `omnigent/server/app.py`. After a server restart, or when many
hosts and runners reconnect at once, these workers all start together:

- Each host worker's first pass runs at once. It then runs every 0.25 s while
  it finds work.
- Each runner worker waits a random 0 to 1 s, then makes its single pass.

The database sees a burst that grows with every session bound to the
reconnecting hosts and runners. The index makes each probe cheaper but doesn't
spread the burst out. Two mitigations complement it, and neither needs a
schema change:

- **Start jitter for host workers.** Delay a host worker's first pass by a
  random 0 to a few seconds, as the runner worker already does with its 0 to
  1 s. A wake from a real enqueue or receipt still runs at once. Inputs saved
  during the jitter wait only that long, and saved inputs already tolerate
  the seconds a sandbox launch takes. Widening the runner worker's range is
  worth measuring too.
- **A per-server cap on concurrent recovery passes.** A semaphore shared by
  the host and runner workers on one server bounds how many full passes run
  at once, for example a few at a time. A worker waits for a slot before each
  full pass, and wakes for a single session skip the cap. This bounds how
  many discovery passes run at once, however many connections arrive. It
  doesn't bound total recovery load: deliveries a pass starts run as their own
  tasks, and single-session wakes skip the cap. A slow pass holds its slot longer, so the cap must stay well above
  one, and a worker whose connection is gone must give up its slot while
  waiting.

Both mitigations are in-process, add no load when nothing reconnects, and
change existing jobs without adding new ones. They can ship before the table,
independently of it.

## Migration, reconcile and dual-write

Schema and code ship separately, in this order:

1. **Schema.** An Alembic revision creates the table and indexes. A separate
   conversation database gets it from `ConversationBase.metadata.create_all`,
   as the other conversation tables do. No code reads or writes the table
   yet. This step needs schema approval and lands first.
2. **Dual-write** behind the `pending_input_index_writes` flag (default off).
   The store writes index rows in every transaction listed above. All reads
   still come from `conversation_items`. A transition checks `expected`
   against the item, then upserts the index row from the result, which also
   covers inputs saved before writes were on. While the flag is off, the
   store adds no statements.
3. **Reconcile.** An operator-run, resumable command, not a server
   background task, with two keyset-paginated passes. Each pass commits one
   batch at a time and saves its cursor:
   - **Conversation pass.** Page `conversations` by `(workspace_id, id)`,
     for example 100 ids per page. For each page, find the ids with pending
     items (`conversation_id IN (...) AND response_id = "pending_input"`,
     through the response-id index) or with index rows (`pending_inputs`
     primary key). For each such conversation, take the conversation lock
     and read the `id`, `status` and `created_at` of its pending items, at
     most `MAX_PENDING_INPUTS`. Then make the index match:
     - insert missing rows
     - overwrite rows whose status or `item_created_at` differs
     - delete orphans whose item is gone
   - **Orphan pass.** Page `pending_inputs` by its primary key and delete
     rows whose conversation no longer exists. No lock is needed, since no
     writer can reach them.

   Because it runs under the same lock as every writer, it can't race a
   claim or a receipt. It is idempotent and safe to rerun at any time. Run it
   once writes are on, and again after any period with writes off or a
   rollback below step 2, before reads come back.
4. **Discovery reads** behind `pending_input_index_reads` (default off). It
   is honoured only while `pending_input_index_writes` is also on. The host
   worker's page uses the index combined with the startup label, as described
   in "Reads after cutover". While it is on,
   each host worker also runs today's item-based page every 10 minutes,
   instead of on every pass. That sweep delivers anything the index and label
   missed, and logs a mismatch counter. It is the existing query at a lower
   rate, so it adds no new kind of load.
5. **Cleanup**, in two stages. Until both are done, an older server that
   crashes between its item and its label leaves an input only the sweep
   can find:
   1. A release removes `pending_input_index_writes`, so it always writes
      the index.
   2. Once that release is the oldest version that can run, including on
      rollback, a later release runs the reconcile once more. It then
      removes the item-based sweep and `pending_input_index_reads`.

   Claims keep checking the item status throughout.

Maintainer approval: the reconcile command and the step 4 sweep are both work
that `docs/EVENT_LOOP_BEST_PRACTICES.md` ("Server background jobs") requires
a maintainer to approve explicitly. The implementation PRs must include that
justification. The sweep replaces a more frequent copy of itself, and the
reconcile is run by an operator rather than on a timer.

A simpler rollout was considered: keep item-based discovery until every
version that can run writes the index, then switch with no label union and
no sweep. It removes the sweep and the crash-window delay above. But it can
only switch safely once no older writer can run, including on rollback, and
the repository's flag rules forbid a rollout step that assumes that. This
plan keeps a live, mixed-fleet-safe switch instead.

Feature-flag checks:

- Both flags are `FeatureDefinition` entries in
  `omnigent/server/feature_flags.py`. They are read through the app's
  `FeatureFlags` provider at each point of use, as `host_saved_input_scan`
  is:
  - Writes are checked inside the store transaction. The store takes a
    predicate from the app instead of a value cached at construction.
  - Reads are checked at the top of each worker pass.

  Nothing caches the value, so the switch is as live as the provider.
- Prerequisite: turn either flag on only under a provider that resolves
  flags live. That means a `FeatureFlags` subclass overriding `enabled` and
  `enabled_for`, which the class already supports. The default provider is
  built once from `OMNIGENT_FEATURES` and can't change without a restart, so
  under it both flags stay off. Off is today's behavior.
- Turning reads off goes back to item reads, which are always complete
  because items are always written.
- Turning writes off also turns reads off. Turning writes back on requires
  another reconcile before reads.
- Mixed fleet: a server older than step 2 inserts items and changes their
  status without touching the index. That is safe at every step:
  - Claims always check the item, so a stale index can't cause a second
    delivery.
  - The host worker's discovery is the index combined with the startup
    label, which older servers write. The only input it misses is an older
    server's input that crashed between its item and its label (see "Reads
    after cutover"). The step 4 sweep finds that input within its interval.
  - Runner and factory discovery stay on items, so they don't change.

  No step assumes the whole fleet is upgraded. Rolling code back below step 2
  leaves the index stale, and rolling forward again runs the reconcile before
  reads.
- Off-path load: none. With writes off the store skips the inserts. With
  reads off the queries are those of today.

## Failure modes

| Failure | Effect | Handling |
| --- | --- | --- |
| Missing index row: an older server, a subclass bypassing the base store, or a manual import | None while the session carries the startup label. Otherwise (a crash between an older server's item and label) the input waits up to the sweep interval. | Label union in discovery, step 4 sweep, reconcile, write-path test |
| Orphan index row (item gone) | A worker visits a session with nothing to do | Settlement and the reconcile delete it |
| Index status differs from the item (an older server's transition, or writes turned off) | At most a needless or delayed visit. Claims check the item, so no duplicate delivery. | Transitions upsert from the item. Reconcile before reads return. |
| Transaction fails or retries (for example a CockroachDB `40001`) | Item and index row commit or roll back together | Values precomputed before the transaction, as `append` does for items |
| Deadlock between writers | None expected | One lock order: conversation, item, index. `delete_conversation` locks its subtree's conversations, sorted by id, before deleting. The reconcile locks the conversation first. |
| Index placed on the metadata database by mistake | Item and index can't share a transaction | The table belongs to `ConversationBase`. A schema test asserts it. |
| Write volume | About three index writes per input over its lifetime | Small table and indexes. The status index changes once per transition. |
| `failed` rows accumulate | Index grows with undelivered bubbles, as items do today | The status filter keeps them out of worker probes. Retention is unchanged. |
| Reconcile on a large `conversation_items` | Long scan | Pages by conversation through the response-id index. Throttled and resumable. |

## Testing (for the implementation)

- Store tests on a real SQLite store. Each covers one write path (append,
  replacement, every transition, settle with and without cancel, delete,
  fork) and asserts that index rows match pending item rows after the call.
  The concurrency cases also run on PostgreSQL and MySQL where CI provides
  them.
- Reconcile tests: an idempotent rerun, a stale status repaired (writes off,
  then retry, then reconcile), orphans removed, and runs concurrent with a
  claim, a receipt and `delete_conversation`.
- Mixed-version tests: an input written and claimed with index writes off
  is still discovered through its label and is never claimed twice once
  reads are on. An input saved with no index row and no label (the crash
  window) is found by the sweep.
- Cleanup-era test: a reader with the sweep removed, next to a writer that
  has index writes off, misses nothing only if the stage 1 release is the
  oldest that can run. This is a guard for the cleanup criterion.
- Lock-order tests: `delete_conversation` concurrent with a transition and
  with the reconcile on the same conversation, on PostgreSQL and MySQL.
- Query-count tests for one idle host-worker page and one idle runner-worker
  page, extending the existing worker tests.
- Flag tests: writes off adds no statements, reads off reads items, and
  turning writes off disables reads.

## Recommendation

Don't build this now. Keep this design for later and measure first.

The host worker now reads only sessions with startup work, and the runner
worker makes one batched pass per connection. Idle passes no longer read
pending rows session by session. What the table would still add:

1. The host worker's discovery probe, which runs on every pass, would touch
   one small table. On a deployment that
   partitions `conversation_items`, it would stop touching every partition.
2. Status checks would stop decoding payloads.

The crash window between the item and its label no longer matters for
discovery, because today's probes read the items themselves.

Its cost is a new table, two flags, a reconcile command, a recurring sweep
during rollout, a five-step rollout, and changes inside `append`, the store's
busiest write transaction.

Two cheaper changes need no schema change. Do them first:

- Add `pending_input_states`, selecting only `id`, `status` and `created_at`
  from items. Use it in `has_undelivered`, `accepts` and the scheduled
  outcome check, so they stop decoding payloads.
- Pass `created_at` from `_expire_unconfirmed`, the one
  `transition_pending_input` caller that omits it, so every claim and
  transition names the item's full primary key.

Build the table if, after those land, the discovery probe still examines rows
across many partitions per call on a partitioned deployment and remains a
significant share of database load. A partial index on `response_id =
'pending_input'` (PostgreSQL, SQLite) would shrink each partition's index. It
wouldn't remove the fan-out, since partitioned indexes are still per
partition and the probe omits `created_at`. MySQL has no partial indexes.
Only a separate table makes discovery independent of partitioning.

If that doesn't hold, the extra table isn't worth its rollout and mixed-fleet
cost.
