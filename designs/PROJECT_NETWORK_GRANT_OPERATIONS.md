# Internal project network grant operations

This slice is inert: `GrantOperations` has an explicit `GrantStore` Protocol,
an authenticated caller value and a separate `ApplySandboxNetworkChange`
Protocol. Only tests implement either boundary. No endpoint, database, runtime
settings, host implementation, dispatch registration or background work is added.
Default additional database load is zero; default WHS calls are **0/minute**.
`assess_access` remains an explicit control-plane inspection, outside proxy paths.

One grant ID is one immutable project/launch/generation/destination/requester
lineage. Request, approval and host confirmation are separate transitions.
Renewals require another independently authenticated decision, retain the first
request time and every old request ID, and consume at most 32 request slots.
Denial, revocation and expiry cannot reopen the lineage. Revocation and host
acknowledgement use separate receipt capacity. Revoke is available to the current
uncapped requester or the project owner in person, using current project access.
Inspection also requires current uncapped Editor authority in this internal API.

Only an authenticated boundary may create `AuthenticatedGrantActor`. Account
generation None means a verified external identity, never missing verification.
The decision lookup supplies the current owner, owner policy, principal permission,
account generations and role/session bindings, including bounded eligible
reviewers and the latest grant. A saved caller supplies no deferred authority.
Providers unable to prove these predicates transactionally must refuse writes.

The future service call runs after intent commit, as the project service identity,
through the session service and routed by host ID to the runner tunnel owner.
Plane all uses the same contract in process. UNIMPLEMENTED, timeout, replacement
or ambiguous replies leave confirmation pending. There is no local-host fallback.
Each explicit attempt makes one service call with at most one host inspection;
there are no automatic retry or inspection loops. A retry keeps the exact command,
generation, conditional version and absolute deadline.
`TrustedHostBinding` must come from the launch owner: no conversion from an
object-identity generation or host monotonic time to durable IDs/timestamps is
defined here. Receipts never report effective permission; inspection requires a
fresh exact provider observation and current authority and expiry checks.

## Conflicted withdrawal recovery

`recover_revoke` is an explicitly authorized withdrawal action, available only
while the same lineage is already revoking. It compares the grant revision and
pending operation, retains the original approval intent and all receipts, and
creates a new withdrawal intent at an exact trusted provider version. It cannot
renew access, reopen the lineage or retarget the prior intent. A capped approval
can supply removal evidence but cannot confirm the original longer approval.

The caller supplies transient `TrustedRevokeEvidence` captured outside the
transaction, bound to the pending revision/operation, original approval, exact
launch, generation and destination. The observation must confirm that original
provider command; its version must not regress the pending withdrawal's fence
or be older than the project's current snapshot. Unknown, unrelated,
expired or missing proof fails closed. A lagging project snapshot need not be
rewritten just to select the observed version for this new conditional revoke.
After an ambiguous delivery, fresh proof may authorize a new operation at the
same exact version; it never authorizes resending or retargeting the old retry.

Each recovery execution uses one bounded lookup and at most one conditional
mutation plus receipt/audit. A conflict gets no receipt or dispatch and requires
another explicit attempt; there is no automatic second lookup. Exact recorded
retries still return their receipt after current authorization checks. Reserve
receipt capacity for a correction independently of the 32 request-ID bound.

Downstream adapters must supply `TrustedHostBinding.bound_expires_at`, the launch
owner's attestation of the actual host deadline in project time. Grant
confirmation requires it to equal the approved deadline; no clock conversion is
invented here. Missing attestations leave grants unconfirmed. Explicit retries
call `apply_pending(..., retry=True)` and implement
`inspect_sandbox_network_change`: one inspection, never another mutation or a
retargeted old command. Superseded retries do no host work. Late replies and
acknowledgements cannot replace a newer pending operation under the CAS.

`GrantInspection` preserves the access fields and adds `confirmation` and
`pending_operation`. Pending intents never report effective permission or
confirmed closure, even with raw provider evidence. Confirmed closure requires
the current withdrawal acknowledgement and fresh matching evidence; missing or
unrelated observations remain pending/unknown. No transport or storage adapter
is implemented in this slice.

## Separate storage approval and rollout

Existing projects, identities and shares supply authority primitives, not network
grant storage. `projects.config` is settings; ticket events belong to tickets and
their outbox; beta documents permit resets. None is used for these grants.

Propose two project-owned tables in a separate additive schema change:

- Grant state keyed by `(workspace_id, project_id, grant_id)`, with revision,
  status, pending operation, immutable trusted lineage, request/approval, absolute
  deadlines and bounded request history. Approve the canonical trusted lineage
  identity and its uniqueness constraint before permitting another grant ID to
  represent the same lineage or bypass the history bound.
- Operation receipts with minimal audit, uniquely keyed by
  `(workspace_id, project_id, grant_id, operation_id)`. Keep original typed command
  equality for idempotency; audit contains only identifiers, actor keys, action,
  revision and timestamp. Add an ordered index
  `(workspace_id, project_id, grant_id, sequence)` for keyset audit pages of at
  most 32. Bound stored commands and reserve capacity for revoke/ack after 32
  requests; never evict old request IDs to regain capacity.

Use named managed sessions and the existing transaction retry helper. Lock account
records in its established order. First creation and updates require keyed current
owner/policy, principal level/share, account-generation and active-role-session
predicates. UPDATE matches grant PK, revision, expected status, pending operation
and generation. Check rowcount before inserting receipt/audit in that transaction.
On zero rows or PK/operation-ID conflict, roll back and make one fresh bounded
authority-checked receipt lookup. Identical actor/command returns its receipt;
different payload conflicts; a stale competing operation gets no receipt or send.

For SQLite, validate fixed PK joins, BEGIN IMMEDIATE isolation, receipt lookup and
indexed keyset audit pages. For managed MySQL, validate current locking reads,
fixed-key join order, exact identity comparisons, rowcount semantics and EXPLAIN
plans for the same shapes. LIMIT alone does not bound a filtered scan. Target one
decision SELECT over fixed keys, one grant INSERT/UPDATE and one receipt/audit
INSERT per accepted operation, plus bounded account-lock reads. Serialization
retries multiply per-attempt budgets. No member enumeration or fan-out is allowed.

Storage work must add bounded project-deletion cleanup and tombstone/replay
semantics, classify both tables as project-keyed in the plane ownership checks,
and keep them writable on the project plane. Review split-database session-binding
coordination and custom permission providers before claiming atomic authority.
Managed stubs and managed migration-version allocation must be checked through
the Managed Omni Engineer during that storage work; neither was accessed here.

Deployment order: approve and deploy additive schema; deploy dormant compatible
storage code; then separately approve activation. Before live use, install one
live default-off admission gate before new I/O, review actual query plans and
load, and verify mixed fleets, rollback and host expiry/stream closure. No
migration, gate, managed version claim or activation is included in this slice.
