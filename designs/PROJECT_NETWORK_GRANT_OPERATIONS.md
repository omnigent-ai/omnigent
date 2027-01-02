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
Original denial, revocation and expiry cannot reopen the lineage. Revocation and
host acknowledgement use separate receipt capacity. Revoke is available to the
current uncapped requester or the project owner in person, using current project access.
Inspection also requires current uncapped Editor authority in this internal API.

Denying a renewal declines only the extension. The lineage keeps the original
approval, request and intent, with their original deadline and actual conservative
expiry. It retains the current revision and denial receipt, first request time and
all consumed request IDs, including the denied ID. The receipt's action is
`deny`, its status is `approved` for the old grant, and its confirmation is
`pending`: it denies the extension and supplies no new host proof. A future store
must atomically persist the rewritten `latest.request_ids`, including the denied
ID, with the grant, receipt and audit. A late denial can be refused and leave an
expired renewal `requested` and ineffective until explicitly revoked.
Pending renewals remain withdrawable against the last approved request. Denial
cannot confirm access, extend expiry or reopen an originally denied/revoked grant.

Only an authenticated boundary may create `AuthenticatedGrantActor`. Account
generation None means a verified external identity, never missing verification.
The decision lookup supplies the current owner, owner policy, principal permission,
account generations and role/session bindings, including bounded eligible
reviewers and the latest grant. A saved caller supplies no deferred authority.
Providers unable to prove these predicates transactionally must refuse writes.
The memory double checks operation conflict handling and dispatch ordering;
whole-snapshot equality does not establish transactional database enforcement.
The eventual storage adapter needs the full keyed authority-predicate matrix for
creation, updates and recovery under its real isolation and locking behavior.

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

`last_acknowledged_approval` and `last_acknowledged_intent` retain the last grant
confirmed through the conditional receipt path. Requesting or approving a renewal
does not overwrite them. Only accepted grant confirmation advances this pair;
withdrawal confirmation advances the version without inventing a grant approval.
Recovery considers exactly this retained pair and the latest project approval's
intent. Fresh evidence can therefore identify the original still-applied grant,
or a renewal that applied but whose reply was lost. Once a later grant is
acknowledged, the older retained pair is replaced and cannot authorize recovery.
No request-history scan or additional store/provider read is introduced.

The caller supplies transient `TrustedRevokeEvidence` captured outside the
transaction, bound to the pending revision/operation, selected approval, exact
launch, generation and destination. The observation must confirm that original
provider command; its version must not regress the pending withdrawal's fence
or be older than the project's stored last acknowledged version. Unknown,
unrelated or missing proof fails closed. Withdrawal needs fresh conditional state
proof, not a UTC mapping of the original deadline. A lagging project record need
not be rewritten to select the observed version for this new conditional revoke.
After an ambiguous delivery, fresh proof may authorize a new operation at the
same exact version; it never authorizes resending or retargeting the old retry.

Each recovery execution uses one bounded lookup and at most one conditional
mutation plus receipt/audit. A conflict gets no receipt or dispatch and requires
another explicit attempt; there is no automatic second lookup. Exact recorded
retries still return their receipt after current authorization checks. Reserve
receipt capacity for a correction independently of the 32 request-ID bound.

Public operations accept only launch-owner `TrustedRevokeEvidence` for local
recovery. Portable recovery evidence stays inside the authenticated remote
verifier and its internal execution path. The Factory adapter has no recovery
verifier or transport and refuses supplied recovery evidence instead of forwarding it.

Downstream adapters must supply `TrustedHostBinding.bound_expires_at`, the launch
owner's attestation of the host deadline in UTC, and `host_clock_bound_us` from
retained trusted launch evidence. The lookup supplies `project_clock_bound_us`
separately from trusted project inputs. No host clock guarantee is available
today: absent host trust produces `host_clock_bound_unavailable` before any grant
or renewal dispatch, with zero grant mutations, receipt writes or host calls in
that attempt. Establish a validated launch clock guarantee before retrying a grant;
never substitute zero uncertainty, an OS estimate or an agent-supplied bound.
Synthetic zero bounds in isolated tests are explicit trusted fixture inputs.

`compare_grant_expiry` is a reusable pure comparison over a verified UTC expiry
window. Local bindings supply the nominal UTC deadline and both clock bounds;
the conservative window is the nominal deadline plus/minus their sum. The local
binding must therefore attest `bound_expires_at` at most the approved
deadline minus the full applicable host plus project uncertainty. A future
portable verifier supplies the authenticated earliest/latest UTC window directly.
The earliest expiry rounds down to microseconds. The latest expiry must never
exceed the approved deadline, including fractional microseconds. The earliest
must still be live and at most `min(2_000_000, 2*(host_bound_us+project_bound_us)+1)`
microseconds shorter than approval. The shared `_clock_tolerance` takes and returns
integer microseconds, or returns `None` for unavailable or invalid guarantees.
It includes one total microsecond for representation error, not one per conversion;
that allowance does not change either clock bound or the latest-expiry check.
Two seconds is a provisional cap for this inactive draft. Invalid, missing or
out-of-window inputs refuse local grant
dispatch. No host monotonic-to-UTC mapping or clock measurement is invented here.

Both local and portable replies feed `confirm`'s conditional receipt path. The
local version source is `GrantRecord.last_acknowledged_version`, copied into the
pending intent; only a matching authenticated reply for that operation can
advance it. The policy context projects that stored value without manufacturing
enforcement evidence. There is no second provider read or fixture-side provider
version update. The original approved intent stays unchanged; the actual
conservative expiry is stored and surfaced on receipts and inspection. Duplicate
receipts never reset a deadline. Out-of-window remote replies may already have
applied: store their conservative expiry when verifiable, keep them pending and
require explicit withdrawal. Errors after possible application are marked
`may_have_applied`; a pre-dispatch clock refusal is not.

An exact saved acknowledgement is replayed after current caller and approval
authority and strict intent/operation/reply conflict checks, before new-proof
record, attempt and clock freshness checks. An approved-grant duplicate now
fails `authority_lost` if approval authority has been lost; previously it returned
the saved receipt. Replay performs no provider work or duplicate receipt/audit
write and never proves current effective access. Both confirmation and pending
delivery apply this rule, including the shared local/remote pending path.

If clock trust is lost after access was applied, an explicitly authorized exact
withdrawal is still allowed. Before sending it, commit one pending receipt and
atomically reserve that attempt against the existing grant, launch, pending
operation and version. Dispatch occurs outside the transaction, at most once;
even timeout or UNIMPLEMENTED leaves that receipt pending. No trusted UTC means
no closure acknowledgement, version advancement or effective access, regardless
of a raw closed response. The original approval and monotonic command deadline
are not reset or retargeted. A duplicate returns the pending receipt without I/O;
another ack ID cannot resend or accept a replay after clock trust returns. A new
conditional withdrawal needs fresh explicit authorization and matching original
approval evidence; no automatic retry or synthetic UTC is permitted. A crash
after reservation may leave an unsent attempt pending rather than risk resending.

Explicit retries with trusted clocks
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

Budget per explicit request/decision/revoke is one bounded lookup and one
conditional mutation with receipt/audit. A CAS loser may use one fresh keyed
receipt lookup, except recovery and confirmation, whose losers stop immediately.
Inspection uses one lookup and no write. Portable confirmation and an untimed
withdrawal reservation each use one lookup and at most one mutation/receipt.
Local dispatch with clock trust uses one admission lookup, one host call, then one
fresh authority lookup and at most one conditional confirmation mutation/receipt.
No path enumerates members, polls, scans extra records or calls WHS.

Downstream verifier work must preserve authenticated operation/nonce/receipt,
launch and version checks and validate clock provenance before constructing
`TrustedGrantConfirmation`. The live caller must establish its own clock bounds;
this contract supplies none. T749 needs the retained host guarantee and verified
UTC window, plus pending-receipt handling when trust is absent. T750 should replay
its refactor over the new dataclass fields, `_policy_context`, `inspect`,
`confirm`/`_confirm_found`, `apply_pending`, and the isolated fixture and notes.
Those are anticipated conflict surfaces; its unmerged work was not inspected.

## Separate storage approval and rollout

Existing projects, identities and shares supply authority primitives, not network
grant storage. `projects.config` is settings; ticket events belong to tickets and
their outbox; beta documents permit resets. None is used for these grants.

Propose two project-owned tables in a separate additive schema change:

- `network_grants` state keyed by `(workspace_id, project_id, grant_id)`, with revision,
  status, pending operation, immutable trusted lineage, request/approval, absolute
  approved/actual conservative deadlines and bounded request history. Add
  `last_acknowledged_version` to this table's proposal only, initialized to zero
  for a new lineage and advanced only by conditional confirmation. Preserve the
  last acknowledged approval and its exact project intent separately from the
  latest pending approval, using the two retained fields above. Persist promotion
  of that pair atomically with the accepted confirmation, version and receipt;
  carry it unchanged through renewal requests and decisions. It adds two bounded
  project-state values to this proposal, not another history or lookup. Never
  reconstruct missing retained state from a live provider version, host-local
  object identity or monotonic clock. Preserve pending uncertainty and receipts.
  No schema, migration, wire or adapter implementation is
  included. Approve the canonical trusted lineage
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
plans for the same shapes. LIMIT alone does not bound a filtered scan. Bound the
eligible-reviewer result with SQL `LIMIT MAX_REVIEWERS + 1`; refuse the overflow
row rather than truncating authority. Review indexed EXPLAIN plans for both
lookup and conditional commit before activation. Target one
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
