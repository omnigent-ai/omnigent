# Launch pricing storage

Running sessions must retain the provider identity they actually launched with
when an agent bundle is republished. A provider name currently has no length
limit. Storing it directly in the 512-character session overrides document can
also prevent a later model switch from fitting.

The existing `inference_snapshot` retains configured provider bindings and the
model catalog at session creation and remains the source for those sessions.
It does not capture later provider detection at runner or native launch, and
legacy or server-bound sessions may have no saved snapshot. The launch reference
fills those gaps without replacing the saved inference configuration.

The schema proposal adds nullable `launch_pricing_context_id` to
`omnigent_conversation_metadata`, using the existing `Uuid16` type. It adds no
pricing reader or writer. The canonical metadata schema declares the column as
deferred: metadata-based database initialization includes it, while ordinary
session reads leave it unloaded. The reference occupies 16 bytes, with
`BINARY(16)` on MySQL and the existing binary representation on other engines.
The complete provider name belongs in the existing artifact store, alongside
the harness needed to select the correct pricing family. This preserves names
without truncation or a new configuration limit. The application follow-up
must define and validate that artifact's versioned representation.

Read and write the reference by the existing `(workspace_id, id)` primary key.
There is no provider lookup or list query on this column, so no secondary
index or foreign key is needed. This migration performs no data backfill;
existing and older-writer rows retain `NULL` and their existing pricing fallback.
It leaves the AP conversation schema and `session_overrides` unchanged.

## Deployment and rollback

This is a standalone schema proposal. Database-owner approval and rollout
review are required before merge. Application changes ship afterward.

An already-running older server can keep using its known columns after this
addition. **An older build cannot restart against the new Alembic revision**:
the existing database initialization guard rejects revisions it does not know.
Deploy a build containing this migration before applying it, including every
replica or job that can reopen the database. Confirm that deployments that
apply migrations on first connection have completed this compatibility step.
This proposal does not change or bypass that guard.

If the column commits before Alembic records this revision, startup can resume
the upgrade. It accepts the existing column only when its reflected type,
nullability and default match the proposed schema. An incompatible column stops
the migration without rewriting the column, its data or the revision ledger.

Normal application rollback leaves the extra column in place and uses a build
that still knows this revision. A downgrade to an earlier build requires
stopping all database clients, using a migration-aware build to downgrade,
then restarting the earlier build. The downgrade removes the reference; it
does not restore launch pricing. After activation, any removal must follow
the database guide's staged deprecation and retention requirements. The
isolated downgrade test is evidence for pre-activation recovery only.

## Inactive application implementation

The application branch adds a launch ledger to the existing metadata database.
The three tables hold initialization admissions, immutable artifact ownership
and response receipts. Their keys start with workspace and session identifiers.
The cleanup index starts with its due time because the maintenance worker scans
across workspaces, then restores each row's workspace scope before acting.
Checkpoints use bounded 8,192-byte binary values; provider names remain in the
artifact store without a new length limit.

Reporting is disabled unless the server sets
`OMNIGENT_LAUNCH_PRICING_CONTEXTS=1`. Current runners accept an optional
initialization admission and acknowledge the captured worker startup identity
before attaching its server-issued context to relay usage. Older peers omit
these fields and keep the existing accounting path. Reusing a worker preserves
its invocation identity; an actual replacement gets a new one. A delayed report
cannot replace the current launch, and a duplicate acknowledgement returns the
original identity without publishing it again.

Provider names and public rates travel as parent-owned spawn metadata, outside
the child's environment. Artifacts contain neither credentials nor endpoint
configuration. An explicitly unknown selection uses catalog prices when known;
it never acquires the current default provider's custom rates.

Every artifact key has a durable owner before external I/O. Only the first
publisher may write it. A retry reads the existing object and validates its
ownership and digest. Interrupted writers expire after five minutes and are
retired before cleanup; a late completion cannot publish their pointer. Cleanup
retains and revisits an unfinished writer's intent because the existing artifact
backends cannot fence a remote write. Acknowledged writes can be hard-deleted
after their bounded receipt pages are removed. Closed admissions retain the
fence against stale initialization for the deleted session.

The usage transaction locks the session and invocation checkpoint together.
Relay completions use persistent response receipts; cumulative reports price
only their own growth beyond an explicit resume baseline. Retired invocations
remain usable for late reports. Authoritative USD is recorded independently of
estimated prices. Forks retain their existing historical behavior and start
without an active launch reference.

This implementation is not activated or approved for rollout. Native launch
publication, capture at the actual SDK/native transport boundary, connected
acceptance and retention/rollout review remain required before enabling it.

## Completion requirements

The schema alone does not fix session pricing. Before activating writes:

- Capture the provider identity from the actual launch decision, including
  runner and native launch paths; retain the matching harness. Republishing a
  bundle must not replace a live session's identity.
- Store nonsecret identity metadata through the workspace's artifact store,
  then publish its reference through the existing conversation store. Define
  ownership, runner-generation checks, resume/fork behavior and artifact
  retirement before enabling this path. Never store credentials in the record.
- Preserve existing behavior for legacy rows and older clients that report no
  launch identity. Pricing failures must remain observable without interrupting
  session accounting.
- Use this context for relay, native cumulative and Claude transcript budget
  estimates, including server-bound contexts. Keep detected-provider caching
  scoped to the workspace and invalidate it when configuration changes.

Validate the migration on an isolated database with
`pytest tests/db/test_migration_launch_pricing_context.py --reruns 0 -n 0`.
The checks render upgrade DDL for SQLite, PostgreSQL and MySQL. SQLite lifecycle
checks cover existing rows and overrides, older SQL writes, typed ORM reference round trips
and pre-activation downgrade. A metadata-create/stamp/downgrade scenario also
covers the initialization boundary used by CockroachDB tests, including ordinary
ORM reads after downgrade. They do not replace live-engine deployment validation
of the revision guard or application acceptance.
