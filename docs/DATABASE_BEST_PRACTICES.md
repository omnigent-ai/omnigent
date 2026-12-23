# OLTP database best practices

The rules Polly and its reviewers apply to Omnigent's schemas, migrations,
queries, transactions, and storage code. Each rule names what to look for in a
diff, its level, when not to report it, and the fix.

## Review contract

**Required** rules are blocking when the PR demonstrably violates them.
**Recommended** rules require judgment about the workload; report them as
non-blocking unless there is also a concrete correctness, security, or required
contract violation. **Optional** practices are design choices. Respect the
conditions attached to each rule.

Scope:

- Apply the guide to new tables and to changes the PR introduces. Existing
  tables do not need a wholesale migration.
- Do not report unchanged historical definitions, code moves, test-only
  fixtures, illustrative examples, or downgrade-only restorations.
- A newly introduced unsafe query or destructive migration is in scope even on
  an old table.
- Existing SQL that the PR uses differently (a new caller, new parameters, or a
  different transaction) is in scope for
  [Bounded queries](#bounded-queries-and-pagination); report other rules on it
  as non-blocking. A projection-only edit, such as a column added to a `SELECT`
  list, does not make the rest of an unchanged statement new.

Findings:

- Cite the guide section, the changed file and line, the table, column, or
  query, and the evidence. End with the fix: the statement, index, or migration
  to write.
- Follow ORM types, migration helpers, constants, validation, and dialect
  variants before concluding that a rule is violated. An engine-specific rule
  applies only on that engine; evaluate the engines the changed code runs on
  (SQLite, PostgreSQL, CockroachDB, MySQL).
- A bound or invariant stated only in prose ("one row per owner") is not
  evidence. Name the schema or code line that enforces it.
- When rules conflict, or a Recommended rule does not fit the workload,
  describe the tradeoff instead of inventing an exception or a speculative
  blocker.

**Optional:** When a PR touches a table, one non-blocking comment may list that
table's pre-existing issues that are cheap to fix, each with its exact action.
This is the only place to report them; do not repeat an issue under several
rules.

## Storage layer and workload

**Required:** Use the existing storage layer: the stores under
`omnigent/stores/`, sessions from `make_named_managed_session_maker` with a
stable operation name ([`AGENTS.md`](../AGENTS.md#database-query-names)), and
Alembic migrations. Large opaque payloads go to the artifact store with a small
reference in the table. Look for a new engine or session factory, a raw DBAPI
connection, a second persistence path, or table DDL (`CREATE`/`ALTER`/`DROP`
`TABLE` or `INDEX`, `metadata.create_all()`) outside
`omnigent/db/migrations/`. Exempt: the existing bootstrap paths
(`omnigent/db/cockroachdb.py`, and `_run_migrations` and
`get_or_create_conversation_engine` in `omnigent/db/utils.py`) and databases
Omnigent does not own, such as a harness's local SQLite file. A new persistence
path needs a stated reason the existing layer cannot serve the feature and
maintainer design review.

**Recommended:** Design keys from the workload: list the inserts, lookups,
orders, pages, updates, and deletes before choosing keys. When the only safe
schema needs a product change (for example group permissions instead of one row
per user), raise it before accepting unbounded work.

**Required:** A PR that adds a table, column, or index states in its
description:

- what the change does and why, and the reason for each deviation from this
  guide;
- for each query shape that reads or writes the new column, index, or table,
  the SQL or a one-line `WHERE` / `ORDER BY` / `LIMIT` description (a keyset
  page is two shapes: first page and cursor page), or that none uses the new
  columns;
- for each new table: rows now and in a year, bytes now, read and write QPS,
  when rows are inserted, updated, and deleted, and the retention or purge.

Other rules take their numbers from this description. A link to another PR does
not supply them. Ask for more figures (peak concurrency, tenant skew) only when
one bears on a finding, and then as non-blocking.

## Bounded queries and pagination

**Required:** Every read and write examines, returns, and affects a bounded
number of rows (`rows scanned = O(limit)`), including subqueries, transactions,
and background jobs. A statement is bounded only when:

- equality on every column of a unique key fixes each lookup to one row, so `N`
  lookups read at most `N` rows; or
- a `LIMIT` of at most **10,001** runs over an index whose columns are the
  equality columns, then the `ORDER BY` columns, and the index serves every
  other filter. A filter the index cannot serve runs after the read, so the page
  reads rows until `LIMIT` of them pass; that is unbounded unless the PR shows
  the filter rejects a bounded number of rows. Add the column to the index, or
  use "Bounded scan" under [Fix patterns](#fix-patterns).

Not bounds: equality on a key prefix (one owner or parent can have any number
of rows), an application cap that is configurable or not enforced on every
write, a current row count, a growth rate, a one-time job, a timeout, or a
product quota. A true invariant independent of growth
(seven days of a week) is a bound. When the caller needs every row and code
enforces a cap of at most 10,000, read `LIMIT cap + 1` and fail when the extra
row returns; otherwise page.

**Required:** Paginate every list operation from its first release, including
previews and APIs whose current limits are small. The one exception is a set
whose cap of at most 10,000 the code enforces on every write path and checks on
read with `LIMIT cap + 1`, failing when the extra row returns.

**Required:** An `IN` list, tuple `IN`, or chain of equality `OR` branches looks
up at most **500** keys per statement. Lists on one index multiply:
`a IN (3 values) AND b IN (4 values)` is 12. A run-time collection
(`col.in_(ids)`) passes only when the caller sends chunks of at most 500 (sorted
by primary key for writes and locking reads) or the code caps the collection at
500 before the statement; a validated cap above 500 does not pass. A tuple counts
as one key; keep a tuple list under the driver's bind-parameter limit too.

**Required:** These shapes read more rows than they return. Report them when the
filter can remove many rows or the range can match many; do not report them on
a statement a full unique key fixes:

- a negative filter (`NOT IN`, `!=`, `<>`, `NOT LIKE`, `~col.in_(...)`), a
  `LIKE` that starts with a wildcard, `NOT` over a range;
- a function or type conversion on an indexed column (`func.lower(col) == x`,
  a string column compared with a number on MySQL), unless an index on that exact
  expression serves the filter and the order on the engines the code runs on;
- `ORDER BY` an expression, a column outside the index, columns from more than
  one joined table, or mixed `ASC` and `DESC` among the columns the `WHERE` does
  not fix by equality (`WHERE owner = ? ORDER BY owner, id DESC` reads the index
  backward and passes);
- an `IN` list on an index column before the `ORDER BY` columns, or a read
  through a prefix-length index;
- `col = ? OR col IS NULL`, or `OR` branches that do not share a leading index
  column;
- a tuple `IN` that skips an index column: `tuple_(a, c).in_(...)` on an index
  `(a, b, c)` scans every `b`; add `b` to the tuple;
- an aggregate (`COUNT`, `SUM`, `MIN(COALESCE(...))`) or `DISTINCT` over an
  unbounded range (`MIN` or `MAX` of a bare column passes only when an index
  leads with the `WHERE`'s equality columns and then that column, so the read
  seeks to the qualifying extremum; a residual filter makes it scan);
- a per-key reduction in SQL, such as a `GROUP BY` derived table that finds each
  key's newest row, unless it reduces a `LIMIT`-capped derived table and detects
  truncation ("Conditional aggregate" under [Fix patterns](#fix-patterns));
- a `LEFT JOIN` whose `WHERE` rejects `NULL` on the right table (it runs as an
  inner join, and the outer read continues until `LIMIT` rows pass that
  filter); an anti-join filter such as `right.id IS NULL` keeps the outer join
  and is judged as a `NOT EXISTS`;
- `UNION`, `UNION ALL`, or a derived table in `FROM`, unless every branch is a
  unique-key lookup or an index seek (equality, at most one range, `ORDER BY`
  on the next index columns in one direction, no other filter, no `GROUP BY`,
  `DISTINCT`, or aggregate) and the branches' bounds sum to at most 10,001. A
  derived table returning only the primary key and the `ORDER BY` columns of the
  index it reads, under an index-backed `LIMIT`, joined back by primary key,
  passes. `EXCEPT` and `INTERSECT` read both sides; for a `NOT NULL` indexed key,
  use `[NOT] EXISTS` with `DISTINCT` where the set semantics matter.
  **Recommended:** `UNION` branches that differ only by a literal in `WHERE`
  and have no `LIMIT` of their own become one query with an `IN` list (a
  literal in the select list needs a `case()` column; keep `DISTINCT` where
  `UNION` removed duplicates). Branches with their own `LIMIT`, such as a top-N
  per owner, stay separate: one `LIMIT` over the merged query returns different
  rows.

Do not report a staged rollout whose end state the description states ("this PR
adds the index; the next PR moves the query to it").

**Required:** Subqueries count toward the statement's bound:

- A correlated subquery (`exists()`, `in_(select(...))`, or a scalar subquery
  that references an outer column) runs once per outer row. The outer rows must
  be bounded and an index must lead with the correlated columns.
- An uncorrelated subquery runs once; add its bound to the statement's.
- A derived table that the engine materializes is written and read again:
  count its rows twice.
- `EXISTS` stops at the first matching row, so it is bounded when an index
  serves its filter.
- `OR` of conditions on parameters only with an `EXISTS`
  (`or_(literal(is_admin), exists(...))`) may run the subquery for every row.
  Decide the parameter part in Python and add the `EXISTS` only when needed.
- A subquery that fixes a column to a value and also correlates it with an
  outer column the outer query already fixes to the same value (`g.owner_id = 1
  AND g.owner_id = o.id` under `WHERE o.id = 1`) repeats the filter; drop the
  correlation. When the outer query does not fix that column, the correlation
  restricts which outer rows match; keep it.
- **Recommended:** two `EXISTS` in an `OR` that differ only by a value become one
  `EXISTS` with an `IN` list.

**Required:** Write keyset cursors with `omnigent.db.keyset.keyset_after`, which
emits a row-value comparison on every engine except MySQL and the expanded
`a > ? OR (a = ? AND b > ?)` on MySQL, where a row-value comparison may seek only
the first index column. Do not hand-write a row-value cursor, and do not use
`OFFSET` for later pages. A cursor on a nullable sort key must handle `NULL`
(`col > NULL` is never true and ends the walk early); prefer `NOT NULL` sort
keys. **Recommended:** the cursor is the page's only range: drop a cursor term on
a column the `WHERE` fixes by equality, and do not put the cursor's `OR` on a
column an `IN` list also filters.

**Required:** Test existence with `select(literal(1)).where(...).limit(1)` or
`exists()`, not `COUNT(*)` compared with zero. Do not report a count the caller
uses as a number, or, on MySQL only, a `COUNT(*) ... FOR UPDATE` that
deliberately locks a range. Elsewhere, guard a check-then-write by locking the
owning parent row with `with_for_update()` or by a unique constraint, which
also covers rows that do not exist yet; PostgreSQL rejects `FOR UPDATE` with
an aggregate. SQLite ignores `with_for_update()`; there, use a session from
`make_named_managed_session_maker(..., immediate=True)`, which starts with
`BEGIN IMMEDIATE`.

**Recommended:** A read that returns or locks more than one row, or has a
`LIMIT`, orders by columns that, with the `WHERE`'s equality columns, contain
the primary key or a `NOT NULL` unique key. Do not report a read whose caller
folds the rows into a map or set, sorts them, or only tests existence, or a
`LIMIT 1` whose matching rows are interchangeable.

**Recommended:** A new inner join names its driving table: a `LEFT JOIN` when
the match always exists (with a test for a driving row without one), two
bounded queries joined in Python with at most 500 keys per `IN` list, or a
MySQL join-order hint. A join is bounded when the driving side reads at most a
`LIMIT` of rows or one row per key and every other table is probed by key;
otherwise the bounded-row rule above makes it blocking. Remove a join that no
column selects, filters, or orders on only when a unique key guarantees the row
count cannot change.

**Required:** A select-list label must not reuse a column's name for a
different value (`func.coalesce(SqlX.title, "").label("title")` beside a
selected or ordered `SqlX.title`); code that reads by name gets the wrong value.
Rename the label.

**Recommended:** Cap long statements on the server, not only in the client:
`SET LOCAL statement_timeout` on PostgreSQL, as conversation search does, or a
`MAX_EXECUTION_TIME` hint of at most 60 seconds on MySQL. A statement that needs
longer reads too many rows; bound it instead.

**Recommended:** On MySQL, pin a plan that statistics can change with
`with_hint(Model, "FORCE INDEX (ix_...)", "mysql")`, as the session journal store
does. **Required:** a hint names an index that exists and is visible.
**Recommended:** the filter binds the hinted index's leading columns.

**Recommended:** Test every variant a query can send: each optional filter
present and absent, and the first page and a cursor page. The store suites run
on SQLite, PostgreSQL, CockroachDB, and MySQL in CI, so one store test covers
each engine. Different bound values or `IN` list lengths are one variant.

## Writes, locking, and transactions

**Recommended:** A write that can touch many rows runs in batches: select a page
of primary keys in the order of the index it walks (`LIMIT n`), then write those
rows by key, repeating the predicate, until a batch is short. An `UPDATE`'s
`WHERE` excludes rows it already changed. Commit per batch when a partial run is
safe; otherwise say how a partial run is handled. PostgreSQL has no
`UPDATE`/`DELETE ... LIMIT` and SQLite has it only in some builds, so use the
key-page form. An index must serve the batch's filter and order. A multi-table
`UPDATE` or `DELETE` cannot take `LIMIT` on MySQL; split it into a key read and
a keyed write. Do not report a write that a full primary or unique key fixes to
one row.

**Recommended:** Replace a loop of single-row `INSERT`s in one transaction with
multi-row inserts of at most 200 rows, sorted by primary key; cap any multi-row
statement at 1,000 rows and below the driver's packet and parameter limits.
Upsert with the dialect's construct in batches of 100 to 200 rows when writers
overlap.

**Recommended:** A transaction that writes several rows takes their locks in one
order on every path: lock them first with one
`select(...).where(key.in_(sorted_chunk)).order_by(key).with_for_update()`, or
issue one single-row write per key in sorted key order. A single `UPDATE` or
`DELETE ... WHERE key IN (sorted ids)` does not fix the order: the engine
chooses the row order, so sorting the list alone does not prevent deadlocks. On
MySQL `REPEATABLE READ`, locking a missing key takes a gap lock, so two
transactions that lock and then insert the same missing key deadlock; use one
upsert. Do not send concurrent writes for one key. Plain managed sessions do not
retry. Run a transaction that can deadlock through `run_write_transaction`
(`omnigent/db/utils.py`), which replays the whole callback on MySQL deadlocks
and CockroachDB serialization failures; the callback holds database work only,
with side effects after it returns.

**Required:** A new or changed `with_for_update()` in a transaction that writes
nothing after it (autocommit included) names what the lock keeps consistent:
the later reads it serializes and the concurrent writer that takes the same
lock. Without that, it is blocking: remove it. Do not set
`SERIALIZABLE` for application transactions (on MySQL every read becomes a
shared lock and read-then-update transactions deadlock); the CockroachDB
schema-change transaction is exempt.

**Recommended:** Any other new or changed locking read, isolation level, or new
caller of a locking read names the concurrent writer it guards against; with
none, remove the lock. Prefer a unique key with duplicate-key handling to a
lock that only tests existence, and `UPDATE ... WHERE <expected state>` that
treats zero rows as a conflict to a read followed by an update. Do not use
shared locks (`with_for_update(read=True)`).

**Required:** Do not add a row that the request path updates on most requests
(a global counter, a "last value" row, a singleton settings or stats row):
writers queue on its lock. Key it by owner, shard a counter into `N` rows keyed
`(owner, counter, shard)` and sum on read, or append one row per event and
aggregate asynchronously with a purge. Do not report a row with no request-path
writer you can name, or one written only by an admin action or a single
serialized job.

**Recommended:** Skip an `UPDATE` that changes nothing; it still locks the row.

## Deletion and normalization

**Required:** Use hard deletion unless code reads deleted rows (a restore path,
an audit or history view, a retention window, a consumer that must see the
delete). Soft deletion needs indexes for the active-row queries and a bounded
purge.

**Required:** A new table that can grow has a cleanup plan: rows are deleted
with their owner, expire by a stored day or time column, or are deleted when
their work completes. A row limit alone is not a plan. A plan the description
defers to a later PR counts when it names the predicate or index that finds
expired rows. Blocking: no plan, soft deletion with no purge, or a purge
`DELETE` with no batch bound. A table with a fixed set of rows that no code path
adds to needs no purge.

**Recommended:** Start in third normal form. A copy of a value is justified when
a query needs it (it leads or completes an index, records a value as of write
time, or avoids a join on a hot path) and one write path keeps it correct; it is
blocking when the PR's code writes the source and never the copy. A column no
write path sets belongs in the PR that first uses it.

**Recommended:** Split small, frequently read or updated columns from large,
rarely used ones into a table with the same primary key, judged by which columns
queries touch together, not column count. When the PR adds a large column to,
or widens, an often-updated row on a table its workload shows is large and
write-heavy, say so with those figures. A split does not waive the column-size
limit.

**Recommended:** A table kept ready for time partitioning (its `created_at` in
the primary key, as conversation items do) keeps that column in every unique
index, since PostgreSQL and MySQL require the partition key in each. A query on
a partitioned table filters the partition column by equality or by a range that
prunes to a bounded set of partitions, and is bounded within them; otherwise it
probes every partition. Retention by dropping partitions needs `RANGE` or `LIST`
partitions on the time column and a job that drops them.

## Primary keys

**Required:** Every table has an explicit primary key, and application code
never updates primary-key columns (delete and insert in one transaction).

**Required:** A new table's primary key leads with the immutable column that
owns the row: the tenant column (`workspace_id`, `account_id`, `user_id`) when
there is one, otherwise the owning queue, lease, worker, or user id. A globally
unique id, a small table, or no per-owner query does not waive this. The one
exception is a table whose dominant lookup comes from a caller that cannot
supply the owner, which the PR must show. A table with no owning entity (a
server-wide registry) keys on its dominant lookup column and says so in the
description. `(owner, id)` with a generated id
needs no second `UNIQUE (id)`; on MySQL a second unique key also lets
`ON DUPLICATE KEY UPDATE` match the wrong row. Changing an existing key's order
is out of scope.

**Required:** Do not use auto-incrementing primary keys: `autoincrement=True`,
`Identity()`, or a lone integer primary key without `autoincrement=False`
(SQLAlchemy makes that one auto-increment).

**Required:** A migration that changes a table's primary-key columns adds, in
the same migration, an index on the old key's columns (unique if callers rely on
it). A `UNIQUE` key the new primary key duplicates, and later the old-key index
once no query uses it, are retired through [Deployment
practices](#deployment-practices) (hints removed, invisible, dropped in a later
migration). Writers that upsert or deduplicate on the old key show how
duplicates are avoided.

**Recommended:** Reflect immutable parent-child relationships in keys
(`conversations` `(workspace_id, id)`, its items `conversation_items`
`(workspace_id, conversation_id, id, created_at)`), and keep keys short:
integers and 16-byte binary ids (`Uuid16`). Measure width in bytes: a `utf8mb4`
character takes up to four, so `VARCHAR(64)` costs up to 258 bytes of MySQL's
3,072-byte index key limit, in every secondary index entry. Key a long free-form
value (path, URL) on its 32-byte SHA-256 and keep the value in the row, citing
the workload figures that make the width costly. Use an ordered id when
insertion locality matters.

## Secondary indexes

**Required:** Every index has an explicit name and serves a query the PR,
`main`, or the description names; a purge index names its `DELETE` or job.

**Required:** A non-unique B-tree index ends with the primary-key columns it does
not already contain. Do not append them to a unique index (that weakens its
invariant); add a separate pagination index. Search or inverted indexes (GIN,
trigram) take no suffix or direction, and a query on one still needs a bounded
plan.

**Required:** Do not add a redundant index: a non-unique index whose columns are
a leading prefix of another index or the primary key with the same partial-index
predicate and collation. A `UNIQUE` prefix index enforces an invariant the
longer index does not, so it is not redundant. Apply the same checks
(uniqueness, predicate, ordering, collation) before removing a prefix index.

**Required:** Do not add descending index parts (`col.desc()` or `text("col
DESC")` in `Index`). Use an ascending index read backward. For an `ORDER BY`
that mixes directions on columns the `WHERE` does not fix by equality, store a
negated column (`neg_created_at`, written with `created_at`) and index it
ascending, or read the whole capped set and sort it in Python (see "Small
bounded set" under [Fix patterns](#fix-patterns)); sorting one page of an
ascending read does not give the rows a mixed-direction page would.

**Required:** Do not reorder, remove, or insert columns of an existing index
(drop and recreate it under the same name with different columns). Add the new
index, move the queries, and retire the old one per
[Deployment practices](#deployment-practices). To extend an index, create the
extended index under a new name, move the queries and hints to it, then retire
the old one the same way: MySQL runs each DDL statement separately, so dropping
and recreating under one name leaves a window where a `FORCE INDEX` naming it
fails.

**Recommended:** Lead with the owning entity where the query permits; put
fine-grained timestamps after the columns that narrow the query; lead a purge
index with the coarsest time bucket the retention allows (a date, not a
microsecond timestamp).

**Recommended:** Weigh write cost. State the update rate of an indexed column
that changes more than once or twice per row (a heartbeat, a state) or index a
coarser column. When a new index replaces one, state the plan to retire the old
one. Scrutinize tables with more than **10 indexes**; on a large, write-heavy
table, name an existing index that could serve the query instead, with the
workload figures.

**Recommended:** A `UNIQUE` index enforces an invariant the application relies
on; first check whether the primary key should express it. Flag one on a
nullable column (any number of `NULL`s pass) unless the PR says what `NULL`
rows mean. A unique index added to an existing table needs a check that the
data holds no duplicates, stated in the migration or PR.

## Columns

### Size

**Required:** Every new column has a size bound, and each stored value is at
most **16,383 bytes**, counting multibyte encoding, serialization, compression,
and encryption overhead. The bound comes from a fixed-size type, an enforced
type limit, or validation on every write path; a declared length on an engine
that does not enforce it, an expected compression ratio, sample data, or
current usage is not a bound. SQLite enforces neither declared lengths nor
types; bound its columns with `sqlite_value_checks` in `db_models.py`, as the
existing tables do. Fix: a byte cap, or the artifact store with a
small reference.

| Definition | Result |
| --- | --- |
| At most 16,383 bytes on every write path | Passes |
| At most 16,384 bytes | Blocking (the boundary is prohibited) |
| `String(4096)` in `utf8mb4` without a byte cap | Blocking (permits 16,384 bytes) |
| Unbounded binary without a byte cap | Blocking |
| BLOB-family type with only an application cap, on MySQL | Blocking (see [Binary payloads](#binary-payloads)) |

**Required:** A string column in a primary key, unique key, or index has
evidence for its length: a limit enforced before the write, an external
specification, or the column it is copied from or joined with. "Other tables
use 255" is not evidence.

**Recommended:** Keep columns as short as the value needs (a 40-byte message does
not need `VARBINARY(1024)`), and scrutinize tables with more than **20
columns**. Values every read and write touches together go in one compressed
payload; keep them apart when one is updated or read alone, or they differ in
encryption or compression.

### Nullability, defaults, and timestamps

**Required:** A column that is never absent is `NOT NULL`. Use `NULL`, not a
sentinel, for missing data, and state what `NULL` means for each new nullable
column in the model or migration ("NULL until the task completes"). For a
numeric enum, use an application zero value for "unspecified" unless `NULL`
means something different.

**Required:** A new table declares no `server_default` except
`CURRENT_TIMESTAMP` on a timestamp column; application code supplies values. A
column added to an existing table may need a default for existing rows and
older code; the migration says so. An application enum default does not justify
`server_default="0"`.

**Required:** Store instants as integer epoch values with a stated unit (seconds
or milliseconds, in the column name or its comment), or as `TIMESTAMP`; not as
`DATETIME`. MySQL `TIMESTAMP` and a 32-bit `Integer` of epoch seconds both end
in January 2038, so an instant that can fall later (an expiry, a scheduled time)
uses a `BigInteger` epoch. Never store or default `0000-00-00 00:00:00`, in a
column default or in a migration's data.

**Optional:** A last-updated column, set by application code. Its absence is
never a finding.

### Types and constraints

**Required:** New definitions avoid these types:

| Avoid | Use instead |
| --- | --- |
| Generated columns (`Computed`) | An ordinary column the application maintains. |
| Foreign keys (`ForeignKey`, `ForeignKeyConstraint`, `op.create_foreign_key`) | Relationships maintained by bounded application operations; cascades make unbounded transactions. |
| `Float`, `Double`, `REAL` | A scaled integer (153 minor units for 1.53, named so the scale is clear; basis points for percentages) or `Numeric` with deliberate precision. |
| Native `Enum` | An append-only integer code mapped in `omnigent.db.enum_codecs`, with a named `CheckConstraint` listing the codes where useful. |
| String enum columns: values from a fixed, code-defined set (a state, type, or kind) | The same integer code. A column whose values a user or an external provider defines stays a string. |
| `JSON`, `JSONB` | A child table for repeated entries, or a bounded opaque binary payload. |
| `Text`, `MEDIUMTEXT`, `LONGTEXT` | A bounded `String(n)` for text, a bounded binary payload for serialized data. |
| `LargeBinary` (BLOB family on MySQL) | `BoundedBinary(max_bytes)`: `VARBINARY(n)` on MySQL, and the cap checked on every write elsewhere. |
| String UUIDs | `Uuid16` (`BINARY(16)` on MySQL). |
| Hex digests as text | The digest's bytes: `BINARY(16)` for MD5, `BINARY(20)` for SHA-1 (including a SHA-1 git object id), `BINARY(32)` for SHA-256. Text only when compared with an existing text column the PR names. |

**Recommended:** A string compared exactly (an id, key, or path) declares a
binary collation on MySQL, whose default collation (`utf8mb4_0900_ai_ci`)
ignores case and accents: `with_variant(MySQLVarchar(n, charset="utf8mb4",
collation="utf8mb4_0900_bin"), "mysql")`, as the memory tables do. A collation
override carries a comment saying why.

### Binary payloads

**Required:** A new binary column declares its bound in its type on MySQL
(`BoundedBinary`, or `VARBINARY(n)` with `n` at most 16,383, or `BINARY(n)` with
`n` at most 255); no
`BLOB`, `MEDIUMBLOB`, or `LONGBLOB`, whatever the application checks. On
`BYTEA` and SQLite `BLOB`, the write-path cap is the bound. A row's bounded
columns must also fit MySQL's 65,535-byte row limit together. An existing BLOB
column is in scope when the PR changes or widens its definition.

**Required:** Do not filter on a binary payload in `WHERE`; extract a queried,
non-encryptable attribute into a typed column. Do not combine values with very
different read or update rates in one payload, and put list values in a child
table, one row per element. Parse payloads in application code, not with
database JSON functions.

**Recommended:** Compress serialized payloads in application code, record the
scheme per row (a versioned envelope), and store the result in a bounded binary
type (`BoundedBinary`, `EnvelopedText`, `EnvelopedJSON`, or
`CompressedText(max_stored_bytes=n, bounded_binary=True)`, which is
`VARBINARY(n)` on MySQL) with the declared bound far below 16,383 bytes where
the payload allows. `CompressedText` without `bounded_binary=True` is a `BLOB`
on MySQL and fails the rule above. Compression
does not replace the byte limit.

### Data that may be encrypted

**Required:** Data that could be encrypted, even with encryption off today, is
opaque: no index, filter, or feature that breaks once it is encrypted. Store it
as bounded binary in one envelope (`EnvelopedText`, `EnvelopedJSON`) that
distinguishes plaintext from ciphertext and carries the encryption metadata;
readers handle both. Not in `Text` or `String` (ciphertext may be invalid in
the character set), and not as separate plaintext and ciphertext columns. Keep
the envelope inside the storage layer. Its overhead counts toward 16,383 bytes.

## Deployment practices

**Required:** Do not change the schema or data a merged migration produces;
environments that already ran it keep the old result. Write a new migration.
An edit that leaves the result unchanged where the migration already ran, such
as making it idempotent, fixing a dialect branch, or building an index
concurrently, is allowed when the PR says why; the rules above apply to what
the edit adds.

**Required:** Put schema changes in a standalone PR, without business logic or
protobuf changes; migration tests belong with it. State the deployment order and
how schema and application roll back independently. Add and backfill before
switching callers; defer destructive cleanup past the compatibility window.
Migration PRs need the reviews in
[CONTRIBUTING.md](../CONTRIBUTING.md#database-migration-reviews).

**Required:** Before dropping a column or table (`op.drop_column`,
`op.drop_table`, or their batch forms), a merged earlier migration renamed it to
a name containing `deprecated` (such as `<name>_deprecated`), and the PR states
the observation period, that no code uses it, and that its data is no longer
needed (for audit or recovery as well). A type change adds the new
column, backfills it, moves readers and writers to it, and retires the old
column through this process. Replacing a column inside one migration (add, copy,
drop, rename) drops the original and is held to this rule.

**Required where supported:** Make an index `INVISIBLE` before dropping it,
observe for several days, then drop it in a later migration; on engines without
invisible indexes, state a staged validation and rollback plan. Never emit
unsupported DDL to follow this. First remove every hint that names the index: on
MySQL a `FORCE INDEX` naming an invisible index fails. An invisible `UNIQUE`
index still enforces uniqueness and costs writes.

**Required:** A data change in a migration (`op.execute` of `UPDATE`, `INSERT`,
or `DELETE`, `op.bulk_insert`, `sa.update(...)`) is bounded and safe to rerun.
Bounded: a full primary or unique key fixes the rows, the rows are a fixed set,
or the change walks a growing table in primary-key batches. Safe to rerun:
every write is idempotent (sets a value rather than incrementing it, inserts
with an upsert or a not-exists guard) or its `WHERE` excludes rows already
changed. A keyed `SET counter = counter + 1` is bounded but not safe to rerun.
MySQL commits each DDL statement implicitly, so a failed migration
cannot roll back its data change. A large backfill runs from application code
before the migration that depends on it.

**Required:** Do not add stored procedures, functions, triggers, or events
(`CREATE PROCEDURE`/`FUNCTION`/`TRIGGER`/`EVENT` in `op.execute`).

**Recommended:** Judge each `downgrade()` as if it runs after the new code wrote
rows. Narrowing what the upgrade widened (a shorter type, a restored `NOT NULL`,
unique key, or constraint) fails or truncates once a row exceeds the old limit;
dropping a column that replaced another loses state the new code wrote only
there. Say when the downgrade is safe, or keep writing both columns until the
new code is past rollback. Dropping what the upgrade added, when nothing else
held that state, is the normal undo.

## Beta tables

Tables prefixed `beta_` (for example `beta_factory_*` for the `factory` flag)
hold versioned payloads for a feature in beta. They follow every rule above,
and also:

**Required:**

- **Isolation.** No foreign keys, and no columns or indexes on core tables. Only
  the feature's own package (for example `omnigent/factory/beta/`) reads, writes,
  or joins them; core paths reach it only through gated hooks that cannot fail
  or slow the core request.
- **Off means no queries.** While the flag is off for a user, no beta query runs
  on their behalf; retention cleanup may.
- **Versioned payloads.** Payloads carry a version (`{"v": n, ...}`); readers skip
  one they cannot parse instead of failing the request.
- **Retention.** Every row is deleted with its owner, expires by a stored time
  column, or is deleted when its work completes, in bounded, paced batches over
  a coarse time index.
- **No in-place breaking changes.** Never alter or drop a beta table's column
  in place. A breaking change creates `beta_<name>_v2`, moves the code, and
  retires the old table by rename before drop.
- **Data may be lost.** A beta table's downgrade drops it; the migration says
  so, and the product labels beta views as beta. Factory is the exception: its
  owner decided its beta-storage views carry no visible label during the Factory
  rollout, accepting that their data may be lost.
- **Leaving beta.** Before the feature reaches users beyond its beta audience, its
  data moves to reviewed, feature-specific tables in their own schema PR.

## Fix patterns

Each works on SQLite, PostgreSQL, CockroachDB, and MySQL unless it says
otherwise. Confirm with `EXPLAIN` (`EXPLAIN QUERY PLAN` on SQLite) on each
engine that rows examined stay near rows returned on a deep page.

- **Bounded page.** One index per query shape: equality columns, then the
  `ORDER BY` columns, ending in the primary key; a range only on the first
  `ORDER BY` column; reject a sort no index serves. Omit the cursor on the first
  page. For wide rows, page over a derived table of key columns and join back by
  primary key.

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

- **Small bounded set.** For a set the code caps at `N` (at most 10,000) that
  callers sort or filter arbitrarily: read by primary key with `LIMIT N + 1`,
  fail if `N + 1` rows return, then sort and filter in Python.
- **Bounded scan, filter in Python.** For a row-local filter the index lacks, or
  many optional filters: read keyset pages and filter each page until enough
  rows are found, a page is short, or a fixed budget of rows examined (at most
  10,001) is spent; then return what was found with the cursor to continue. A
  reduction across rows (newest per key, dedupe, count) cannot resume from a row
  cursor: reduce a complete capped set ("Small bounded set") and fail on
  truncation, or keep the result in a table maintained on write; a count stopped
  by the budget is reported as incomplete, never as a total. Run a `NOT` range
  as its complementary ranges, and an `OR` across columns as one bounded query
  per branch on its own index, merged by the sort key with duplicates dropped.
- **Conditional aggregate.** Keep only index columns in the bounded derived
  table's `WHERE` and move the other filter into the aggregate,
  `func.sum(case((condition, col)))`; detect truncation when `COUNT(*)` of the
  derived table reaches its `LIMIT`.
- **Chunked keys.** `for chunk in itertools.batched(sorted(ids), 500):`.
- **Batched write by key.** One transaction per batch, so locks are released
  between batches and a stopped run resumes where it left off:

  ```python
  while True:
      with self._session("purge_expired_events") as session:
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
                      SqlEvent.id.in_(ids),
                      SqlEvent.expires_at < cutoff,
                  )
              )
      if len(ids) < 200:
          break
  ```

- **Multi-row insert and upsert.** `session.execute(insert(Model), rows)` with
  rows sorted by primary key. Upsert as `upsert_preference_row` in
  `omnigent/db/preference_rows.py` does: `on_conflict_do_update` on the
  PostgreSQL (also CockroachDB) or SQLite insert, `on_duplicate_key_update` on the
  MySQL insert.
- **Lock in key order.** Lock with one
  `select(...).where(key.in_(sorted_chunk)).order_by(key).with_for_update()`,
  then write. A batch that walks a secondary index while other paths write by
  primary key reads its keys without a lock first, then locks them with that
  ordered read, repeating the batch predicate so rows that changed in between
  drop out, before writing. On SQLite, `with_for_update()` takes no lock; use
  an `immediate=True` session instead.
- **Batch jobs.** Read work keys ordered by primary key, split them into batches
  of at most 500 keys (the `IN` cap), and run a fixed number of batches at a
  time.
- **Parent with unbounded children.** Mark the parent deleted by primary key and
  return. Child writes lock the live parent before inserting. A purger claims
  one marked parent with a conditional `UPDATE` of a lease column, deletes its
  children in bounded batches, then deletes the parent once none remain. A
  restore succeeds only while no purger holds the parent.
- **Per-group sequence numbers.** A counter row per group, locked, read,
  incremented, and used in one transaction. `MAX(...) + 1` then insert races.
- **Retire an index.** Remove the hints naming it, make it invisible where
  supported and observe, then drop it in a later migration. Usage data names
  candidates, not proof: an unread `UNIQUE` index may still enforce an
  invariant, and a prefix index is redundant only if no query relies on its
  order (on MySQL, `WHERE a = ? ORDER BY <primary key>` is served by `(a)`,
  since InnoDB appends the primary key).
