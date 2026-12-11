# OLTP database best practices

Use this guide when designing or reviewing Omnigent's application schemas,
queries, transactions, and storage code. It is the database reference for Polly
and its reviewers, and is maintained alongside the code it governs.

## Review contract

**Required** rules are blocking when the PR demonstrably violates them.
**Recommended** practices require judgment about the workload; report them as
non-blocking unless there is also a concrete correctness, security, or required
contract violation. **Optional** practices are design choices. Respect the
conditions attached to each rule.

Apply this guide to new tables and changes introduced by the PR. Existing tables
do not need a wholesale migration to satisfy it. Do not report unchanged
historical definitions, code moves, test-only fixtures, illustrative examples,
or downgrade-only restorations as new schema violations. A newly introduced
unsafe query or destructive migration is still in scope even on an old table.
Existing SQL that the PR uses differently, such as a new caller, new parameters,
or a different transaction, is in scope for the bounded-read rules below; report
other rules on it as non-blocking. A projection-only edit, such as a column added
to a `SELECT` list, does not make the rest of an unchanged statement new.

For every finding, cite the guide section, changed file and line, affected
table/column/query, and concrete evidence. Follow ORM types, migration helpers,
constants, validation, and dialect variants before concluding that a rule is
violated. Engine-specific explanations apply only to that engine; evaluate the
schema across the engines supported by the changed code. When requirements
conflict or a recommendation does not fit the workload, describe the tradeoff
for maintainers instead of inventing an exception or a speculative blocker.
A bound or invariant the author only states in prose, such as "there is only
one row per owner", is not evidence unless the schema or the code you read
enforces it; name the file and line that does. End each finding with the
concrete fix, preferably as the statement, index, or migration to write.

**Optional:** When a PR touches a table, one non-blocking comment may list that
table's pre-existing issues that are cheap to fix, each with its exact action.
This is the only place to report them. Do not list what is fine, and do not
repeat an issue under several rules.

## Quick checklist

- Reuse the application storage layer and managed migrations.
- Bound reads, writes, and transactions. Paginate every list API from launch,
  with an index that bounds scanned rows as well as returned rows.
- Keep `LIMIT` at most 10,001 and every `IN` list, tuple list, or `OR` chain at
  most 200 keys per statement. Page with a keyset cursor, never `OFFSET`.
- End the `ORDER BY` of multi-row, locking, and limited reads in a unique key.
- Batch multi-row writes, lock rows in primary-key order, and give every
  locking read a reason.
- Give every growing table a cleanup path, and describe new tables' workload
  and query shapes in the PR.
- Start with third normal form. Prefer hard deletion when product behavior
  does not require soft deletion.
- Give every table an explicit, stable primary key that leads with its
  immutable owner; keep it compact and preserve parent-child locality.
- Build named indexes for actual queries, including the primary-key columns
  needed for deterministic pagination. Avoid redundant and unused indexes.
- Keep every new column value **below 16,384 bytes**, including serialization
  and encoding overhead. Store large payloads in the artifact store.
- Declare a new binary column with a length-bounded type on engines that have
  one: `VARBINARY(n)` or `BINARY(n)` on MySQL, never a BLOB-family type. An
  application-side cap supplements the declared bound; it does not replace it.
- Use compact types, explicit nullability, binary UUIDs, and exact numeric
  representations. Avoid the prohibited types and constraints below.
- Treat encryptable data as opaque and keep its storage format unambiguous.
- Stage destructive changes with a reversible observation period, and keep
  schema and application rollouts independently deployable and reversible.

## Storage layer and workload design

**Required:** New features must use the existing application storage
abstractions. In Omnigent, these are the stores under `omnigent/stores/`, managed
SQLAlchemy sessions, and Alembic migrations. Use
`make_named_managed_session_maker` and stable operation names as described in
[`AGENTS.md`](../AGENTS.md#database-query-names). Use the artifact store for
large opaque payloads and retain small references in relational tables.

Transactional consistency with existing storage can justify retaining that
storage path. Before introducing a separate persistence path or bypassing the
managed client/migration layer, document why the existing abstraction cannot
support the feature, why the feature cannot be redesigned to use it, and obtain
maintainer design review. This is a requirement to reuse and extend the
repository's storage layer, not to adopt another storage service.

**Recommended:** Design the schema around known and plausible future workloads.
List insert, lookup, ordering, pagination, update, and deletion operations before
choosing keys. For a messaging application, both conversations and messages need
paginated chronological lists from the first release; deleting a conversation
must handle arbitrarily many messages in bounded batches.

The workload may also need to change to make a safe schema possible. For
example, group-based permissions avoid updating every individual user's access
when creating a conversation shared with a large department. Discuss such
product changes before accepting unbounded database work.

**Required:** A PR that adds a table, column, or index describes how it is used,
since the diff alone does not show the production workload:

- A few sentences on what the change does and why, and the reason for each
  deviation from this guide.
- The SQL, or an equivalent one-line description of `WHERE`, `ORDER BY`, and
  `LIMIT`, for each query shape that reads or writes the new column, index, or
  table. A keyset page is two shapes: the first page and a cursor page. If no
  `WHERE` or `ORDER BY` uses the new columns, say so instead.
- For each new table, a workload: rows now and in a year, bytes now, read and
  write QPS, when rows are inserted, updated, and deleted, and the retention or
  purge.

Other rules read their numbers from this description. Ask for more figures,
such as peak concurrency or tenant skew, only when one bears on a finding, and
then as non-blocking. A link to another PR does not supply these items; ask the
author to copy the statement into this PR.

## Bounded queries and pagination

**Required:** Every read and write must examine, return, and affect a bounded
number of rows. Bound transactions and background jobs with batches as well.
A bound can come from a finite set of full unique keys, an explicit limit, or a
true invariant independent of product growth, such as the seven days of a week.
A current tenant size or configurable product quota is not such an invariant.

**Required:** Every list operation must be paginated from its first release,
including previews and APIs whose current product limits are small. Do not defer
pagination until the data grows.

**Required:** Design queries and indexes so `numRowsScanned = O(limit)`.
Returning few rows with `LIMIT` does not bound an otherwise unbounded scan.

- Paginate over an index containing the filter and ordering columns, plus
  enough key columns to identify each row uniquely. The pagination order must
  match a supported traversal of the index.
- Use a deterministic continuation key, including tie-breakers for duplicate
  sort values. Deep offset pagination that scans all prior pages does not meet
  the scan bound.
- Include limits in subqueries when an outer limit alone does not bound their
  work. Apply the same analysis to updates, deletions, and purge jobs.
- Verify execution plans against the intended indexes and constrain plans where
  supported and needed to preserve the bound. A covering index for the filters
  and ordering is the starting point; verify the actual plan and residual
  filters rather than assuming the index guarantees bounded work.

**Required:** A statement is bounded only when one of these holds:

- equality on every column of a unique key fixes each lookup to one row, so `N`
  lookups read at most `N` rows; or
- a `LIMIT` of at most **10,001** over an index whose columns are the equality
  columns, then the `ORDER BY` columns, and that serves every other filter. A
  filter the index cannot serve runs after the read, so the page reads
  `LIMIT` divided by the fraction of rows that pass.

Equality on a key prefix, such as the owner or the parent, does not bound the
rows: one owner or one parent can have arbitrarily many. An application cap,
a current row count, a growth rate, a one-time job, or a timeout is not a bound
either, even when documented. When the caller needs every row and the code
enforces a cap of at most 10,000, read `LIMIT cap + 1` and fail when the extra
row comes back; otherwise page.

**Required:** An `IN` list, a tuple `IN`, or a chain of equality `OR` branches
looks up at most **200** keys per statement. Several lists on one index
multiply: `a IN (3 values) AND b IN (4 values)` is 12 keys. A collection bound
at run time (`col.in_(ids)`) passes only when the caller sends it in chunks of
200 or fewer (sorted by primary key for writes and locking reads), or the code
holds the collection to 200 before the statement. A validated cap above 200 does
not pass. Use a lower cap for tuples on a wide composite key.

**Required:** Report each of these shapes when the filter can remove many rows
or the range can match many. Each reads more rows than it returns:

- A negative filter (`NOT IN`, `!=`, `<>`, `NOT LIKE`), a `LIKE` pattern that
  starts with a wildcard, a function or type conversion on an indexed column, or
  `NOT` over a range. No index range serves them.
- `ORDER BY` an expression or a column outside the index, an `ORDER BY` that
  mixes `ASC` and `DESC`, an `IN` list on an index column before the `ORDER BY`
  columns, `col = ? OR col IS NULL`, an `OR` across different columns, or a read
  through a prefix-length index. The engine sorts every match before `LIMIT`.
- An aggregate (`COUNT`, `SUM`, `MIN(COALESCE(...))`) or `DISTINCT` over a range
  with no bound. `MIN` or `MAX` of a bare indexed column with no `GROUP BY` is
  fine.
- A per-key reduction in SQL, such as a `GROUP BY` derived table that finds each
  key's newest row and joins back. It reads every row of each key's history.
- A `LEFT JOIN` whose `WHERE` rejects `NULL` on the right table. It runs as an
  inner join and keeps reading outer rows until `LIMIT` of them match.
- `UNION`, `UNION ALL`, or a derived table in `FROM`, unless every branch is a
  unique-key lookup, or the branches' bounds sum to at most 10,001 and each is an
  index seek: equality before at most one range, `ORDER BY` on the next index
  columns in one direction, no other filter, and no `GROUP BY`, `DISTINCT`, or
  aggregate. A derived table that returns only primary keys under an
  index-backed `LIMIT` and joins back by primary key also passes. `EXCEPT` and
  `INTERSECT` read both sides in full; bound them another way, such as
  `NOT EXISTS` on an indexed key, rather than splitting them.

Do not report a statement that a unique key fixes, or a staged rollout whose
end state the PR description states, such as "this PR adds the index; the next
PR moves the query to it".

**Required:** Write keyset cursors with `omnigent.db.keyset.keyset_after`. It
emits a row-value comparison on SQLite and PostgreSQL and the expanded form
`a > ? OR (a = ? AND b > ?)` on MySQL, where a row-value comparison may seek only
the first index column. Do not hand-write a row-value cursor for MySQL. Do not
use `OFFSET` for later pages. A cursor on a nullable sort key must handle
`NULL`, since `col > NULL` is never true and silently ends the walk; prefer
`NOT NULL` sort keys.

**Required:** Check existence with `SELECT 1 ... LIMIT 1` (for example
`select(literal(1)).where(...).limit(1)` or `exists()`), not with `COUNT(*)`
compared with zero. An index must serve the filter. Do not report a count the
caller uses as a number, or a `COUNT(*) ... FOR UPDATE` that deliberately locks a
range (see [Writes, locking, and transactions](#writes-locking-and-transactions)).

**Recommended, non-blocking:** A read that returns or locks more than one row,
or that has a `LIMIT`, orders by columns that, together with the `WHERE`'s
equality columns, contain the primary key or a `NOT NULL` unique key. Without
it, a `LIMIT` keeps arbitrary rows, pages skip rows, and locking reads take
locks in plan order. Prefer the order the index already gives. Do not report a
read whose caller folds the rows into a map or set, sorts them, or only checks
that a row exists, or a `LIMIT 1` whose every matching row has the same effect.

**Recommended, non-blocking:** Make the driving table of a new inner join
explicit: a `LEFT JOIN` when the matching row always exists (with a test for a
driving row with no match), two bounded queries joined in the application with
at most 200 keys per `IN` list, or, on MySQL, a join-order hint. A join is bounded
when the driving side reads at most a `LIMIT` of rows or one row per key, and
every other table is probed by key; otherwise the rules above make it blocking,
and a join hint does not fix it. Remove a join that no column selects, filters,
or orders on only when a unique key guarantees the row count cannot change.

**Recommended, non-blocking:** Cap long-running statements on the server, not
only in the client: a client, pool, or socket timeout stops the caller while
the statement keeps running. Use `SET LOCAL statement_timeout` on PostgreSQL, as
conversation search does, or a `MAX_EXECUTION_TIME` hint on MySQL, at most
60 seconds. A statement that needs more reads too many rows; bound it instead.

**Recommended, non-blocking:** Test every variant a query can send: each
optional filter present and absent, and the first page and a cursor page. Each
variant has its own plan. The store suites run on SQLite, PostgreSQL,
CockroachDB, and MySQL in CI, so a store test checks the variant on each
engine. Values that only change bound parameters, or `IN` lists of different
lengths, are one variant.

## Writes, locking, and transactions

**Recommended, non-blocking:** Run a write that can touch many rows in
batches. Loop until a batch changes fewer rows than its size, and make an
`UPDATE`'s `WHERE` exclude the rows it already changed so the loop ends. Commit
each batch separately when the operation can stop part way and rerun; otherwise
explain how a partial run is handled. `UPDATE ... LIMIT` and `DELETE ... LIMIT`
exist on MySQL and CockroachDB but not on PostgreSQL or default SQLite builds, so
the portable batch reads a page of primary keys (`ORDER BY` the index it walks,
`LIMIT n`) and then writes those rows by sorted primary key, repeating the
selection predicate. That form also locks rows in primary-key order, which avoids
deadlocks with writers that update the same rows by key. Do not report a write
that equality on a full primary or unique key fixes to one row.

**Recommended, non-blocking:** Replace a loop of single-row `INSERT`s in one
transaction with multi-row inserts of at most 200 rows per statement, sorted by
primary key. Cap any multi-row statement at 1,000 rows and a byte bound below the
driver's packet and parameter limits. Upsert with the dialect's statement
(`ON CONFLICT` on SQLite, PostgreSQL, and CockroachDB; `ON DUPLICATE KEY UPDATE`
on MySQL) in batches of 100 to 200 rows when writers overlap.

**Recommended, non-blocking:** When one transaction writes several rows with one
statement per row, take the locks in one order that every writer of those rows
uses: lock them first with one `SELECT ... FOR UPDATE` over the sorted full keys
(at most 200 per statement, ordered by the key), or write them in one statement,
or sort the keys and write in that order on every path. Skip the locking read for
a single row. On MySQL under `REPEATABLE READ`, locking a key that does not exist
takes a gap lock, so two transactions that lock and then insert the same missing
key deadlock; use one multi-row upsert there. Do not send concurrent writes for
the same key; merge them or route each key to one writer. Retry the whole
transaction on deadlock and serialization errors; the managed session helpers
replay MySQL deadlock victims and CockroachDB serialization failures.

**Required:** A new or changed `SELECT ... FOR UPDATE` (`with_for_update()`) in a
transaction that writes nothing after the read, autocommit included, buys
nothing and is blocking; remove it. Do not set `SERIALIZABLE` for application
transactions: on MySQL it turns every plain read into a shared lock, and
transactions that read and then update the same rows deadlock. The CockroachDB
schema-change transaction is exempt.

**Recommended, non-blocking:** Every other new or changed locking read, isolation
level, or new caller of an existing locking read names the concurrent writer it
protects against, such as concurrent replacement of the same rows or a delete of
the parent. If there is none, remove the lock. Prefer a unique key with
duplicate-key handling over a lock that only checks existence, and a conditional
`UPDATE ... WHERE <expected state>` that treats zero affected rows as a conflict
over a read followed by an update. Do not add shared locks
(`with_for_update(read=True)`); use one of those alternatives, or an exclusive lock
when one is needed. Keep locking transactions short.

**Required:** Do not keep a row that the request path updates on most requests,
such as a global counter, a "last value" row, or a singleton settings or stats
row. Concurrent writers queue on its lock. Key the row by its owner when writes
spread across owners; shard a counter into `N` rows keyed by
`(owner, counter, shard)` that reads sum, stating `N`; or append one row per event
and aggregate asynchronously, with a purge. Do not report a row with no
request-path writer you can name, one written only by an admin action or a
periodic job, or one written by a single serialized batch job.

**Recommended, non-blocking:** Skip an `UPDATE` that changes nothing. It still
locks the row and runs as a write.

## Deletion, normalization, and vertical splits

**Required:** Use hard deletion unless application behavior requires soft
deletion. When soft deletion is necessary, design the active-row queries and
eventual purge operations with appropriate indexes and bounded batches.
Soft deletion is needed only when code reads deleted rows: a restore path, an
audit or history view, a retention window, or a consumer that must see the
delete. If the PR has no such reader, suggesting hard deletion is non-blocking.

**Required:** A new table that can grow has a cleanup plan: its rows are
deleted with an owning entity (one row per live session or lease, with no
history), expire by a stored day or time column, or are deleted when their work
completes. A row limit alone is not a plan. A plan the PR description states for
a later PR counts when it names the predicate or the index that finds expired
rows. Blocking: a growing table with no plan, soft deletion with no purge, and a
purge whose `DELETE` has no batch bound (a `LIMIT`, a batch size, or equality on
a full unique key). A table whose fixed set of rows the PR names, and that no
code path adds to, needs no purge. Deleting a parent with an unbounded number of
children follows the pattern under [Fix patterns](#fix-patterns).

**Recommended:** Start in third normal form: every non-key column depends on
the whole primary key, and no non-key column depends on another non-key column.
Deviate only for a documented, compelling reason. Normalization reduces
duplication and the work needed to keep copies consistent, and makes familiar
relational tools and query patterns easier to use. A copy is justified when a
query needs it (it leads or completes an index, records a value as of write
time, or avoids a join on a hot path) and one write path keeps it correct. It
is **blocking** when the PR's own code writes the source and never updates the
copy, since drift is then certain. Ask the author to drop a column that no write
path sets, or add it in the PR that first uses it.

**Recommended:** Consider vertically splitting small, frequently accessed fields
from larger, rarely accessed fields into tables with identical primary keys.
This can improve buffer-pool locality and reduce disk I/O. With full-row binary
logging or change-data capture, it also avoids copying unchanged large fields on
every update to a small field. Account for the cost of keeping both tables
consistent. Separate metadata or lifecycle entities can preserve third normal
form. A vertical split does not waive the column-size limit. Judge the split by
which columns queries read and write together, never by column count alone. It
is blocking only when the PR adds a large column to, or widens, a row that is
updated often, on a table its workload shows is large and write-heavy.

## Primary keys

**Required:** Every table must have an explicit primary key. It identifies a row
uniquely and stably. Treat it as immutable; model a key change as a delete and
insert with the necessary consistency guarantees.

**Recommended:** Choose keys with physical locality in mind. In clustered
storage engines, rows are stored in primary-key order. MySQL/InnoDB has this
property; for TiDB, explicitly choose a clustered primary key when appropriate
and account for limitations on later primary-key changes. Do not assume that a
primary key physically clusters rows on every supported engine.

- Put the immutable owning entity first, as required below. This keeps an
  owner's rows together and helps active owners' working sets fit in the buffer
  pool. Do not put mutable ownership in the key merely to achieve this layout.
- Reflect immutable parent-child relationships in keys. For example, users can
  have `(user_id)`, conversations `(user_id, conversation_id)`, and messages
  `(user_id, conversation_id, message_id)`. Moving a message between conversations
  then requires delete-and-insert semantics; omit the parent component if that
  conflicts with the required identity model.
- Keep key types short: appropriately sized integers and 16-byte binary IDs are
  good choices. Long strings consume index space and length budgets; clustered
  primary keys are also carried in secondary indexes.
- Consider ordering within binary IDs. Random UUIDs or uniform hashes scatter
  an owner's rows; use an ordered UUID scheme when approximate insertion order
  is useful. If a long hierarchical path needs a compact key, consider preserving
  prefix locality rather than hashing the whole path uniformly. Any abbreviated
  hash scheme also needs collision handling to preserve unique row identity.

**Required:** A new table's primary key leads with the immutable column that
owns the row: the tenant column (`workspace_id`, `account_id`, `user_id`) when
the table has one, otherwise the id of the owning queue, lease, worker, or user.
A globally unique id, a small table, or the absence of per-owner queries does
not waive this. The one exception is a table whose dominant query is a lookup
by a non-owner key from a caller that cannot supply the owner; the PR must show
that the caller lacks it. A generated id is unique by construction, so
`(owner, id)` needs no second `UNIQUE (id)`; a second unique key also lets a
MySQL `ON DUPLICATE KEY UPDATE` match the wrong row. Changing the order of an
existing primary key is out of scope.

**Required:** Application code must not update primary-key columns; delete and
insert the row in one transaction. A migration that changes which columns form
the key adds an index on the old key's columns in the same migration (unique
where callers rely on the old key's uniqueness), and a later migration drops it
once no query uses it. Writers that upsert or deduplicate on the old key must
show how duplicates are avoided under the new key.

**Recommended, non-blocking:** Measure key width in bytes: a `utf8mb4` character
can take four bytes, so `VARCHAR(64)` costs up to 258 bytes against MySQL's
3,072-byte index key limit. A free-form string in the key, such as a path or URL,
on a table with secondary indexes multiplies index size by rows times indexes.
Either drop a key column the remaining columns make redundant, with evidence, or
key on a 32-byte SHA-256 of the value and keep the value in the row, rechecked on
read. It is blocking when the PR's workload shows the cost is dangerous.

**Required:** Do not use auto-incrementing primary keys. A leading auto-increment
key groups inserts by statement time rather than ownership, can concentrate
inserts at the end of the table, and complicates online migrations. As part of a
composite key it can also require an additional globally unique index.

## Secondary indexes

**Required:** Indexes must support real query patterns and the bounded-scan
requirement. Give each index an explicit name, since generated names can differ
across engines and break queries that reference an index by name.

**Required:** Include the full primary key at the end of non-unique ordered
secondary indexes, such as B-tree indexes, appending only key columns not already
present. This provides unique tie-breakers for pagination. Prefer explicit
columns even on engines that implicitly append the primary key; the optimizer
may not reliably use implicit suffixes, and other engines may not provide them.
Preserve the intended key of a unique constraint: appending primary-key columns
to it can weaken the uniqueness it enforces. Add a separate pagination index if
the unique index cannot support the required traversal.

Specialized search or inverted indexes, such as GIN, have different structures;
do not mechanically append primary-key columns or assign a sort direction to
them. Queries using them still need evidence of bounded work and a supported
pagination path; a search index alone does not establish either property.

**Recommended:** Put the owning entity first where the query permits it. Some
cross-owner workloads need a different leading column. Fine-grained timestamps
usually belong later in the index, after the columns used to narrow the query.
For purging, use the coarsest time buckets that still meet application retention
requirements, while keeping each purge bounded: a daily purge with an N-day
retention can lead with a date, not a microsecond timestamp.

**Required:** Do not add an index that is redundant with the leading columns of
another index. Before removing a prefix index, verify equivalent uniqueness,
predicates, ordering, collation, and query support: a shorter unique index, for
example, may enforce an invariant that a longer index does not. Remove unused
indexes through the staged process in [Deployment practices](#deployment-practices).

**Recommended:** Scrutinize tables with more than **10 indexes**. This is a review
trigger, not an automatic rejection. Each index consumes disk and cache space
and adds write I/O. Updating an indexed column also moves its entry, potentially
to a different disk page. Frequently updated, fine-grained timestamps can be
particularly expensive; coarser values can reduce this churn.

**Optional:** Use unique indexes when needed for application invariants. First
check whether the primary key should express that identity instead. Where
possible, include the owning entity as a prefix. Account for added locking and
deadlock risk; in MySQL, unique-index writes also bypass the change-buffer
optimization available to eligible non-unique secondary-index writes. Unique
indexes are permitted, not categorically banned.

**Required:** Do not introduce descending indexes. For ordered indexes, use
ascending order and a backward traversal where appropriate, and verify the query plan.
Descending-index support and semantics vary across engine versions; a descending
query order alone does not require a descending index. For an `ORDER BY` that
mixes directions, store the column negated (for example `neg_created_at`, set
with `created_at`) and index it ascending, or sort a bounded page in the
application.

**Recommended, non-blocking:** For each index the PR adds, name the query it
serves, in the PR, on `main`, or stated in the description for a later PR; a
purge index names its `DELETE` or job. Leave out an index no query needs. When
an indexed column changes after insert more than once or twice per row, such as
a heartbeat timestamp or a state, state the update rate or use a coarser
column. When a new index replaces an existing one, state the plan to retire the
old one. Adding an index to a large, write-heavy table that already has many
indexes is blocking when the workload shows the write cost is dangerous and an
existing index could serve the query.

**Recommended, non-blocking:** A `UNIQUE` index needs a real invariant the
application relies on. Flag one on a nullable column (it allows any number of
`NULL`s) unless the PR says what `NULL` rows mean, and one that exists only so
lookups work without a key column the callers actually have. A unique index
added to an existing table needs a check that the data holds no duplicates.

**Required:** Do not reorder, remove, or insert columns of an existing index in
place. Add the new index, move the queries to it, and retire the old one through
[Deployment practices](#deployment-practices). Appending columns is allowed. An
index hint (`with_hint(..., "FORCE INDEX (...)", dialect_name="mysql")`) must name
an index that exists and is visible.

## Columns

### Size and layout

**Required:** Every column must have a size bound. For every **new** application
column, each stored value must be **less than 16 KB (16,384 bytes)**, including
columns added to existing tables and columns in new tables. The maximum allowed
size is **16,383 bytes**. This per-value limit also applies to binary payloads;
there is no larger BLOB allowance.

The bound may come from a fixed-size type, an enforced type/constraint limit, or
application validation on every write path. Check actual dialect behavior:
declaring a string length is insufficient on an engine that does not enforce
it. Account for multibyte encoding, serialization, compression, and encryption
overhead in the bytes actually stored. Expected compression ratios, small
defaults, sample data, nullability, and current usage are not upper bounds.

An unbounded type without such enforcement is blocking. Require a strict byte
cap or move the payload to the artifact store with a small database reference.
Passing the size check does not permit a type prohibited elsewhere in this guide.
In particular, a binary column must also satisfy the declared-type rule under
"Opaque binary payloads": where the engine has a length-bounded binary type, the
column's own type must carry the bound, and an application-side cap alone does
not pass.

| Definition or enforced storage limit | Size-policy result |
| --- | --- |
| At most 16,383 bytes on every write path | Passes the size check |
| At most 16,384 bytes | Blocking: includes the prohibited boundary |
| Unbounded binary without a byte cap | Blocking |
| BLOB-family column with only an application-side byte cap, on an engine that has `VARBINARY` | Blocking: see "Opaque binary payloads" |
| 4,096 characters at up to four bytes each, without a byte cap | Blocking: permits 16,384 bytes |

**Recommended:** Keep columns as short as the application needs. Choose string
lengths deliberately; an arbitrary `255` is not a justification. Scrutinize
tables with more than **20 columns**, without treating that count as a hard cap.
Room to grow alone does not justify a size: when the value's size is known, a
40-byte message does not need `VARBINARY(1024)`. Evidence for a length is a
limit enforced before the write, an external specification, or the column the
value is copied from or joined with; "other tables use 255" is not.

**Required:** A string column in a primary key, unique key, or index needs that
evidence for its length, since its bytes count against the index key limit in
every entry.

**Recommended, non-blocking:** Values that every read and write touches together
belong in one compressed payload, not several large columns. Keep them apart
when an update sets only one, a read path loads only one, or they differ in
encryption or compression.

### Nullability, defaults, and timestamps

**Required:** Mark a column `NOT NULL` if the value can never be absent. Use `NULL`
for missing or unspecified data instead of non-null sentinel values. For a
numeric enum, prefer an application-supplied zero value for unspecified/default
unless `NULL` has a meaning distinct from every enum value. State what `NULL`
means for each new nullable column in the model or migration, for example "NULL
until the task completes" or "NULL for rows that predate this column";
"nullable for flexibility" is not a meaning.

**Required:** Do not declare database `DEFAULT` values on new tables, except
`CURRENT_TIMESTAMP` for timestamp columns. Application code must intentionally
supply values. Defaults may be necessary when adding columns to existing tables
so that existing rows and older application versions remain compatible; explain
that migration requirement. Application enum defaults do not authorize a new
table's SQL `DEFAULT 0`.

**Optional:** Include a last-updated timestamp. On MySQL, a non-null
`TIMESTAMP(6)` with `DEFAULT CURRENT_TIMESTAMP(6)` and
`ON UPDATE CURRENT_TIMESTAMP(6)` can maintain it automatically. Implement and
test equivalent behavior for other supported engines rather than copying
engine-specific syntax unconditionally. Its absence is never a finding.

**Required:** Never store or default a timestamp to `0000-00-00 00:00:00`.
Although some engines accept it, it is not a valid date and can break replication
and downstream tools.

### Types and constraints

**Required:** Follow these rules for newly introduced definitions:

| Avoid | Use instead or reason |
| --- | --- |
| Generated columns | Maintain an ordinary column in application code when needed, with explicit consistency handling. This is a justified normalization tradeoff and avoids engine/tooling compatibility problems. |
| Foreign-key constraints | Maintain relationships through bounded application operations. Cascading deletes can create unbounded transactions, and online table replacement is difficult with incoming foreign keys. |
| `FLOAT` or `DOUBLE` | Use an appropriately sized integer, scaled integer, or `DECIMAL` with deliberate precision and scale. Binary floating point cannot represent most decimal fractions exactly. |
| Native SQL `ENUM` | Use compact integer codes with a single application/protobuf definition and stable numeric values. Avoid string spellings, capitalization errors, and conflicting lexical versus enum ordering. |
| `LONGBLOB` or `LONGTEXT` | These permit excessively large values. Use bounded fields or artifact storage. |
| `BLOB` or `MEDIUMBLOB`, including SQLAlchemy `LargeBinary` without a MySQL variant | Use `VARBINARY(n)`, or `BINARY(n)` for fixed-size values, with `n` at most 16,383. In SQLAlchemy, `LargeBinary()` and `LargeBinary(n)` both render as BLOB types on MySQL; declare the bound with `with_variant(VARBINARY(n), "mysql")`, as `Uuid16` does with `BINARY(16)`. Engines whose binary type has no length (`BYTEA`, SQLite `BLOB`) take the same cap from application validation. |
| Native SQL `JSON` | Normalize repeated entries into a child table, or use a bounded opaque binary representation when relational access is unnecessary. |
| `TEXT` or `MEDIUMTEXT` | Use bounded strings for actual text, or a bounded binary payload for serialized/compressed data. Charset checks on text columns are incompatible with arbitrary compressed or encrypted bytes. |
| String UUIDs | Use 16-byte binary UUID storage. In Omnigent, reuse `Uuid16` and its dialect variants rather than storing formatted UUID strings. |
| Hex digests as text | Store a fixed-width digest at its byte width: MD5 as `BINARY(16)`, SHA-1 (including a git commit SHA) as `BINARY(20)`, SHA-256 as `BINARY(32)`. A text column is allowed only when it is joined with or compared to an existing text column that the PR names. |
| String enum columns | A column holding one of a fixed set of names (a state, type, or kind) uses a stable, append-only integer code mapped in `omnigent.db.enum_codecs`. Ask whether the set is fixed when a short string column might be one. |

For exact quantities, choose the smallest sufficient integer type or an exact
decimal. For example, store 1.53 currency units as 153 minor units; name the
column to make the scale clear. A percentage with two fractional decimal places
can use integer basis points from 0 through 10,000. Choose enum storage large
enough for its codes, such as an unsigned byte for 0 through 255 or an unsigned
small integer for 0 through 65,535 on engines that support those types; provide
compatible mappings on other engines.

Use dedicated diagnostics and observability for human-readable enum or payload
inspection instead of compromising the storage representation for direct
database browsing.

### Opaque binary payloads

**Required:** A new binary column must declare its bound in the column type on
every supported engine that has a length-bounded binary type. On MySQL that is
`VARBINARY(n)`, or `BINARY(n)` for fixed-size values, with `n` at most 16,383;
`BLOB`, `MEDIUMBLOB`, and `LONGBLOB` are not permitted for new columns, whatever
the application checks. On engines without such a type (`BYTEA`, SQLite `BLOB`)
the size cap above, enforced on every write path, is the bound. A bare
SQLAlchemy `LargeBinary()` therefore fails this rule unless the definition
carries a `VARBINARY` or `BINARY` variant for MySQL. Also account for MySQL's
aggregate row-size limit (65,535 bytes across all of a row's columns): several
individually compliant `VARBINARY(n)` columns can exceed it together, so reduce
the declared bounds, split the row, or use artifact storage when they would.
Existing BLOB columns are in scope only when the PR changes their definition.

**Recommended:** Prefer structured columns or artifact storage when they
suffice. Depending on engine and row format, large values can require off-page
I/O, increase cache pressure, and force disk-backed temporary tables. Full-row
binary logging can copy an unchanged payload every time another field in the
row changes. Keep the declared bound as small as the payload needs, far below
the 16,383-byte maximum where possible.

**Required:** Do not filter on BLOB payloads in `WHERE` clauses. Extract queried
attributes into dedicated typed columns where they are not encryptable. Do not
combine values with substantially different read or update frequencies into one
payload: retrieving or rewriting the entire parcel wastes resources when only
one small component is needed. Consider separate columns or a vertical split.

Repeated/list values usually belong in child tables with one row per element.
Opaque JSON-like parcels make partial updates expensive, complicate indexing,
vary widely in size, and invite unbounded growth. Parse and transform payloads
in application code rather than spending database CPU on JSON parsing. Reuse
the storage abstraction for simple key-value needs.

**Recommended, not currently a blocking requirement:** Compress serialized BLOB
payloads in application code before storing them. Record the compression scheme
in a column name or, preferably, a versioned envelope/protobuf field so readers
can identify it per row. An opaque representation should not need database-side
inspection. Compression does not replace an enforced stored-byte limit.

### Data that may be encrypted

**Required:** Treat any data that could be encrypted as opaque to the database,
even when encryption is currently disabled. Do not index it or build filters and
features that will fail once encryption is enabled.

Store such data as bounded binary bytes in a column declared per "Opaque binary
payloads" (`VARBINARY(n)` on MySQL), with an explicit envelope such as a
protobuf `oneof` distinguishing plaintext from ciphertext. Include the
encryption configuration/metadata needed to interpret the encrypted variant.
The structure must make the variant clear without parsing arbitrary payload
headers, keep at most one representation, and require readers to handle both.
Keep this envelope private to the storage layer rather than exposing it as the
public API representation.

Do not store arbitrary ciphertext in `TEXT` or `VARCHAR`: it may not be valid in
the column's character set. Do not maintain separate plaintext and ciphertext
columns whose mutual exclusivity every caller must remember to enforce.
Combining encryptable fields into one envelope is reasonable when they are
accessed together; separate envelopes can suit independently accessed subsets.
Encryption and envelope overhead count toward the same 16,383-byte maximum.

## Deployment practices

**Required:** Before dropping a column or table, establish that no code uses it
and its data is no longer needed. First rename it to a deprecated name, then
observe the deployment for a stated period of days or weeks, and only then drop
it in a later migration. Unknown readers can be recovered quickly by reverting
the rename; recovering dropped data requires backups. Coordinate the rename
with application compatibility and document the observation/rollback evidence.

**Required where supported:** Make an index `INVISIBLE` before dropping it.
Start in development/staging, then a representative production deployment, and
observe for several days before broader removal. Visibility can be restored
quickly; rebuilding an index may take hours or days. On engines or versions
without invisible indexes, provide a staged validation and rollback plan that
demonstrates queries remain supported. Never emit unsupported DDL merely to
follow this process. Before making an index invisible or dropping it, remove
every index hint that names it: on MySQL a query whose `FORCE INDEX` names an
invisible index fails. An invisible `UNIQUE` index still enforces uniqueness, and
an invisible index still costs writes until it is dropped.

**Recommended, non-blocking:** Judge each `downgrade()` as if it runs after the
new code has written rows. A downgrade that narrows what the upgrade widened (a
shorter string or binary type, a smaller integer, a restored `NOT NULL`, unique
key, or constraint) fails or truncates once a row exceeds the old limit. A
downgrade that drops a column the upgrade added to replace another loses the
state the new code wrote only there. State in the migration and the PR when such
a downgrade is safe and how to check it, or keep the old column and write both
until the new code is past the point of rollback. Dropping what the upgrade
added, when nothing else held that state, is the normal undo.

**Required:** Put schema changes in a standalone PR. Do not bundle them with
business logic, protobuf definitions, or other changes to the application
binary. Migration tests and documentation belong with the schema change.
Document deployment order and compatibility so schema and application releases
can be deployed and rolled back independently. Plan additive changes and
backfills before switching callers; defer destructive cleanup until the
compatibility window has elapsed. Follow the
[database migration review requirements](../CONTRIBUTING.md#database-migration-reviews).

## Beta tables

Tables prefixed `beta_` hold data for features still in beta behind a feature
flag, such as the `beta_factory_*` tables for the `factory` flag. They let a beta
feature store versioned payloads in a few generic tables, so most changes to the
feature need no schema change. These rules apply in addition to the rest of this
guide, not instead of it.

**Required:**

- **No exemptions.** Beta tables follow every rule above, including the
  16,383-byte value limit, bounded queries and pagination, owner-first primary
  keys, named indexes, and a cleanup path for every row.
- **Isolation.** A beta table has no foreign keys and no columns or indexes on
  core tables. Core code never reads, writes, or joins it; only the beta
  feature's own package (for example `omnigent/factory/beta/`) does, and core
  paths reach that package only through gated hooks that cannot fail or slow
  the core request.
- **Off means no queries.** While the feature's flag is off for a user, no beta
  table query runs on their behalf. Retention cleanup may keep running.
- **Versioned payloads.** Payloads carry a version (`{"v": n, ...}`), and readers
  skip a payload they cannot parse rather than failing the request.
- **Retention.** Every row is deleted with its owner, expires by a stored day or
  time column, or is deleted when its work completes. Purges run in bounded,
  paced batches over a coarse time index.
- **No in-place breaking changes.** Never alter or drop a column of a beta table
  in place. A breaking change creates a new table (`beta_<name>_v2`), moves the
  code to it, and retires the old table through the rename-before-drop process
  in [Deployment practices](#deployment-practices).
- **Data may be lost.** Beta data may be reset at any time, so a beta table's
  downgrade drops it. Its migration says so, and the product labels beta views
  as beta.
- **Leaving beta.** Before a beta feature is enabled beyond its beta audience,
  its data moves to reviewed, feature-specific tables in its own schema PR.

## Stored procedures

**Required:** Do not introduce stored procedures. Keep application logic in the
managed application data-access layer, where it can be reviewed, tested, and
deployed consistently across supported databases.

## Fix patterns

Use these patterns to fix the findings above. Each works on SQLite, PostgreSQL,
CockroachDB, and MySQL unless it says otherwise. Check the plan with `EXPLAIN`
(`EXPLAIN QUERY PLAN` on SQLite) on each engine the code runs on, and confirm
that rows examined stay near rows returned on a deep page.

- **Bounded page.** Build one index per query shape: equality columns, then the
  `ORDER BY` columns in order, ending in the primary key. Put a range only on the
  first `ORDER BY` column. Each supported sort order gets one index; reject an
  unsupported sort instead of sorting unindexed. Page with `keyset_after`, and omit
  the cursor on the first page. For wide rows, page over a derived table that
  returns only the key columns and join it back by primary key. On MySQL, pin the
  index with `with_hint` when the plan is unstable.

  ```python
  stmt = (
      select(SqlItem)
      .where(SqlItem.workspace_id == workspace_id)
      .order_by(SqlItem.created_at, SqlItem.id)
      .limit(page_size)
  )
  if cursor is not None:
      stmt = stmt.where(
          keyset_after(dialect_name, (SqlItem.created_at, SqlItem.id), cursor)
      )
  ```

- **Small bounded set.** When a set is truly capped at `N` (at most 10,000) and
  callers need arbitrary sorts or filters, read it by primary key with
  `LIMIT N + 1`, fail the request if `N + 1` rows return, then sort and filter in
  the application.
- **Bounded scan, reduce in the application.** For a filter the index does not
  contain, a per-key reduction (newest row per key, dedupe, count), or many
  optional filters, read keyset pages of the index and filter or reduce each page
  in the application until enough rows are found or a page comes back short. Run a
  `NOT` range as its complementary ranges, and an `OR` across columns as one bounded
  query per branch on its own index; merge by the shared sort key, drop duplicate
  keys, and advance one cursor to the last emitted row.
- **Conditional aggregate.** When filtered rows only feed an aggregate, keep only
  index columns in the bounded derived table's `WHERE` and move the filter into
  the aggregate as `SUM(CASE WHEN <filter> THEN <col> END)`, with no `ELSE`. Detect
  truncation from `COUNT(*)` of the derived table reaching its `LIMIT`.
- **Chunked keys.** Send collections in sorted chunks:
  `for chunk in itertools.batched(sorted(ids), 200):`.
- **Batched write by primary key.** Select a page of keys, then write those rows by
  key, repeating the predicate so a row another writer changed in between is left
  alone. Commit each batch when partial progress is safe.

  ```python
  while True:
      ids = session.scalars(
          select(SqlEvent.id)
          .where(SqlEvent.workspace_id == workspace_id, SqlEvent.expires_at < cutoff)
          .order_by(SqlEvent.expires_at, SqlEvent.id)
          .limit(200)
      ).all()
      if ids:
          session.execute(
              delete(SqlEvent).where(
                  SqlEvent.workspace_id == workspace_id,
                  SqlEvent.id.in_(sorted(ids)),
                  SqlEvent.expires_at < cutoff,
              )
          )
      if len(ids) < 200:
          break
  ```

- **Multi-row insert and upsert.** Insert batches with `insert(Model).values(rows)`
  or `session.execute(insert(Model), rows)`, sorted by primary key. Upsert with the
  dialect's construct, as `upsert_preference_row` in `omnigent/db/preference_rows.py`
  does: `on_conflict_do_update` from the PostgreSQL insert (also used for
  CockroachDB) or the SQLite insert, and `on_duplicate_key_update` from the MySQL
  insert.
- **Lock in key order.** Lock the rows a transaction writes with one
  `select(...).where(key.in_(sorted_chunk)).order_by(key).with_for_update()`, then
  write them; or sort the keys and write in that order on every path. For a batch
  that walks a secondary index while other paths write by primary key, read the
  keys without a lock first, then write by sorted key.
- **Batch jobs.** Sort work by primary key (in the database's collation, by reading
  keys with `ORDER BY`), split it into batches of at most 1,000 rows, and run a fixed
  number of batches at a time rather than one task per batch.
- **Parent with unbounded children.** Mark the parent deleted by primary key and
  return. Child writes lock the live parent in the same transaction before
  inserting. A purger claims one marked parent with a conditional `UPDATE` of a
  lease column, deletes its children in bounded batches, then deletes the parent
  only when no children remain. A restore succeeds only while no purger has claimed
  the parent. Page candidate parents with a keyset cursor over the deletion index.
- **Per-group sequence numbers.** Keep a counter row per group with a primary key
  on the group. In one transaction, lock it, read the next value, increment it, and
  insert. A read of `MAX(...) + 1` followed by an insert races and deadlocks.
- **Retire an index.** Remove the hints that name it, make it invisible where the
  engine supports it and observe, then drop it in a later migration. Treat usage
  data as candidates, not proof; a `UNIQUE` index may be unread yet still enforce
  an invariant. A left-prefix index is redundant only if no query relies on its
  order, such as `WHERE a = ? ORDER BY <primary key>` served by `(a)`.
