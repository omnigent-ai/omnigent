# Factory ticket digest rollout and rollback

Ticket digests store a frozen recipient, membership and text in each member event's
`notification_batch` metadata. These values are private. Every API reader sharing
the database must hide that key before any worker writes it. Encryption at rest
and removing metadata after settlement do not protect an older API reader while
it serves a pending event.

## Reader prerequisite and writer gate

The supported reader rollback floor is `df8a614f`, the merge of
[#15986](https://github.com/omnigent-ai/omnigent/pull/15986), and the release that
contains that merge. The reader slice was reviewed at `dcbc6c49`. Both activity and attachment readers must use the canonical
`public_event_payload` helper, which removes `notification_batch` and
`notification_handoff`. The compatible reader has been on `main` since 2026-12-05.

Digest writes follow `factory` by default. A deployment with compatible readers
needs only `OMNIGENT_FEATURES=factory`; the normal deployment, owner and project
gates still apply. Deployments sharing a database with any reader below the floor
must explicitly set `-factory_digest_writes` on every writer until all readers
meet the floor.

1. Deploy that reader release to **every consumer** sharing the database,
   including API and tool-service readers and inactive instances that can receive
   traffic after failover. Merging the reader PR alone is not deployment. Remove
   older images from automatic rollback and scale-out configurations. Record the
   release that establishes the reader floor.
2. If deploying writers before every reader meets the floor, use
   `OMNIGENT_FEATURES=factory,-factory_digest_writes`. The explicit opt-out stops
   new batch and singleton reservations while immediate comment and review
   handoffs continue normally. New digest candidates remain pending. Existing
   frozen reservations may still drain, using their original recipient and ID.
3. Only after the deployment owner verifies the entire consumer fleet meets the
   floor, remove any `-factory_digest_writes` opt-out. The writer then follows
   `factory` automatically; a separate positive flag is unnecessary. Feature
   values are captured per process, so changing the environment requires replacing
   the affected processes.

Do not enable the writer during a rolling upgrade that still has readers below
this floor. The writing process's own serializer version is not sufficient.
These instructions authorize no deployment or production change.

## Singleton recipient reservations

An event too large for a full frozen manifest reserves only its recipient in its
core ticket-event envelope, under the existing private `notification_batch` key.
The compact version-1 shape is `{"version": 1, "singleton": "<session id>"}`. It
copies no event text and uses no beta storage. The store validates and
canonicalizes the recipient through the deployment's SessionIdCodec; its public
id is opaque metadata and need not be a UUID. The event row lock freezes the
first recipient and pending state together. Retries retain that recipient after a
router change and skip if that session is gone. The stable input ID remains based
on the event, and the original 24-hour event deadline does not change.

A compact reservation that still cannot fit, or is unreadable, is retried at the
normal 30-second retry interval and skipped at the original event deadline. It is
never delivered to a newly selected router without a durable recipient.

The compatible-reader floor remains the release containing `df8a614f`: those
readers hide the entire reserved key regardless of its contents. The compact
shape is used only with `SINGLETON_PENDING`; ordinary batch manifests retain
their existing version and author-only semantics. Older intermediate workers can
ignore the compact recipient or expect the discarded beta reservation. Before a
worker downgrade, fence writers and let a compact-aware worker drain or settle
all pending singleton reservations. That worker must also understand the
deployment's session codec: an older UUID-only worker cannot drain reservations
for opaque public IDs. The existing fenced cleanup removes compact metadata too,
after settlement. No beta document cleanup is required by this
format, and no new table, column, index or code registry entry is introduced.

## Reservation expiry

A frozen reservation expires 24 hours after its oldest member was written. All
members settle together, so atomic settlement shortens younger members' retry
windows by less than 15 seconds for human activity and less than 180 seconds for
background activity. This is the existing tradeoff for keeping settlement atomic.

## Rollback while manifests exist

The normal supported rollback target is a release at or above the reader floor.
Keep compatible readers serving for the entire rollback. Set
`-factory_digest_writes` on every writer, replace the processes and wait for old
instances and their in-flight transactions to finish. That stops new reservations
but permits the replacement workers to finish existing frozen reservations.
Turning the gate off does **not** remove manifests already stored, including
manifests retained on queued or skipped events. A reader-only release does not
process the new reservation states. Drain with a writer-capable build while its
write gate is off before downgrading the worker, or retain the reservations for
recovery when a writer-capable build returns.

Before downgrading to an older worker, also drain `ROUTER_PENDING` claims with a
worker that understands them; the write gate stops new router claims while
existing ones drain.

A rollback below the reader floor requires all of the following, under the
normal deployment-owner approval:

1. Disable new reservations everywhere as above. Drain both `BATCH_PENDING` and
   `SINGLETON_PENDING` events. If a recipient is unavailable, keep compatible
   readers until the normal retry/expiry policy finishes, or obtain an explicit
   decision to abandon those notifications. Do not silently discard them as part
   of metadata cleanup. Saved inputs already accepted by the router retain the
   input queue's normal lifecycle.
2. Stop or fence **all** processes that can rewrite event delivery metadata,
   including notification workers, scheduled recovery, old instances and API-side
   handoff settlement. Pause Factory mutation traffic or stop the relevant API
   processes, and wait for every in-flight request, pass and SQL transaction to
   finish. Closing the background gate stops workers, not API-side writes. A flag
   value on one process, or the cleanup method's acknowledgement argument, is not
   a fleet-wide fence. Keep compatible read-only API traffic available if needed.
3. In the configured application maintenance environment, with its normal Factory
   cipher, background principal, account and workspace scopes, enumerate every
   workspace/project present in the bounded outbox metadata pages across
   `NOTIFICATION_STATES`. Include projects that are disabled or no longer listed;
   terminal events can still hold manifests. For each scope, call
   `SqlAlchemyProjectTicketStore.cleanup_notification_batches` in pages, passing
   the previous `next_cursor` as `after`, until it returns `None`.
4. Start a second complete walk at `after=None`, using `dry_run=True` in every
   scope. Every page must report `manifests == 0`. Keep the fence throughout both
   walks. Unreadable payloads or any still-pending reservation stop the procedure;
   they do not count as a clean verification. Retain the compatible readers until
   the problem is resolved.
5. Only after the second walk is clean may readers below the floor receive
   traffic. Keep digest writers disabled after rollback. Never roll back to an
   unpublished intermediate writer build that lacks the writer gate.

The maintenance method scans at most 32 events plus one lookahead per call, in
primary-key order within one workspace and project. It removes only the batch
metadata and preserves public payload fields, event identity and delivery state.
It refuses a page containing an active batch or singleton reservation. The
`writers_fenced=True` argument records the operator's acknowledgement of step 2;
it does not implement that step. The operation is restartable and idempotent,
and uses the existing table and primary key, with no schema migration.

Example within an already authorized and configured workspace/account scope:

```python
cursor = None
while True:
    page = store.cleanup_notification_batches(
        project_id, writers_fenced=True, after=cursor
    )
    cursor = page.next_cursor
    if cursor is None:
        break

cursor = None
while True:
    page = store.cleanup_notification_batches(
        project_id, writers_fenced=True, after=cursor, dry_run=True
    )
    assert page.manifests == 0
    cursor = page.next_cursor
    if cursor is None:
        break
```

This example covers one scope. Rollback requires the complete inventory and
verification of every scope in steps 3 and 4.

## Deleting a batch member

A reservation freezes event snapshots. Deleting one ticket deletes that ticket's
own events but does not rewrite the copies of its snapshot in surviving members'
private manifests. A pending batch can therefore still deliver its original
frozen text, and its surviving members settle together. The copies also remain
after settlement, until the surviving tickets are deleted or the explicit,
fenced rollback cleanup above removes the metadata. Deleting the last member
removes the event-held copies. Already accepted router inputs and conversation
history follow their ordinary retention rules; deleting a ticket does not retract
a message already sent to the router.

This documents the existing delivery contract; it does not introduce a new data
erasure promise or change the singleton fallback. The pending product and
turn-authority approval is separate from the reader rollout prerequisite.
