# Inactive network-change transport

`planes/network_changes.py` has no runtime caller, route mounting, registration,
capability advertisement, storage, settings, flag or launcher integration. Merely
deploying it adds zero reads, writes, tasks or traffic. Additional workspace host
service calls are **0/minute**. Reverting these new files rolls back this slice.

## Boundaries and protocol

The project plane commits authorization and immutable intent before delivery and
owns acknowledgement. Its service identity authenticates over the existing
private plane boundary. The committed host ID supplies the routing header to the
session pod holding the runner tunnel; the header confers no authority.
`AuthenticatedProjectService` is trusted ingress context, never JSON or an
unverified workspace header. Service authentication precedes parsing and lookup.

The session receiver uses one injected exact-key lookup to verify the entire
workspace/project/grant, host/session/runner, durable launch ID/generation,
destination and capability. It checks the authenticated tunnel owner/workspace,
captures the connection capability and pins its generation on dispatch. Missing
tunnels return `no_tunnel` with no forwarding. Missing capability returns
`unsupported`; generic TCP support does not imply network-change support.
Tunnel matching uses the existing tenant-scope normalization: workspace zero
and the unscoped default connection compare equal. An unscoped connection
never matches a nondefault workspace.

Version 2 carries `WireNetworkIntent`, a bounded attempt ID and `apply` or
`inspect`. The wire intent has exactly six required fields: `key`,
`operation_id`, `request_id`, `destination`, `expected_version`, `expires_at`.
`project_intent_to_wire` explicitly copies only those fields from the project
`NetworkIntent`; its `last_acknowledged_version` stays in trusted project state.
Never serialize the project dataclass directly. A seventh field is invalid in
the request, nested request echo and accepted evidence. This preserves the
frozen version 2 contract without adding defaults or ignoring unknown fields.
Each explicit attempt must use a new attempt ID while preserving the intent.
The wire limit is 128 KiB; identifiers, rules and route fields also
have fixed bounds. HTTP/JSON between planes becomes framed HTTP on the existing
runner tunnel. Neither endpoint is registered by this module. An all-in-one
deployment can explicitly invoke the same session receiver in process.

Only trusted runner dispatch may supply the launch context to the injected
launch receiver. Its owner must bind the exact provider capability and local
generation, deduplicate operation IDs atomically for the entire grant lifetime,
reject conflicting reuse and retain bounded history without eviction. State
belongs at that shared launch owner, never in a session pod. The owner must
serialize the exact expected-version CAS with deduplication and retirement
across pods. Retain at most 32 approvals plus one reserved withdrawal, without
evicting history to regain capacity, and fence approvals after withdrawal.
Preserve the earlier of the original deadline and provider limit across retries,
refuse elapsed deadlines and retire before replacement. This slice supplies a
Protocol and contract fixtures, not another local provider adapter.

The reply echoes the request and reports `observed`, `unsupported`, `rejected`,
`no_tunnel`, `unconfirmed` or `clock_bound_unavailable`. Observed evidence includes
the accepted intent, resulting version, an ordered UTC observation interval and
effective access/closure evidence. `observed_earliest` and `observed_latest` are
signed integer Unix microseconds, inclusive, in the range
`[-9223372036854775807, 9223372036854775807]`. The earliest endpoint rounds down
and the latest rounds up from already trusted UTC nanoseconds, using integers.
The previous scalar `observed_at` has no fallback and version 1 is unsupported.
Opaque Python generations and host monotonic times never cross the wire. The
launch owner must validate fresh local observations and clock correlation before
exporting conservative UTC values. Unsynchronised clocks may refuse confirmation.
The whole observation interval must fit in `[call_start - local_error,
call_end + local_error]`; clipping an interval to that window is forbidden.
Each hop supplies its own explicit trusted clock guarantee covering the whole
widened call window. No default zero-error guarantee exists. The transport's
exact-evidence predicate does not implement bounded effective acknowledgement.
The project separately checks current authority, pending operation and the later
verifier's policy. Shorter accepted expiry is reported without attesting longer
permission. A receipt is no traffic grant.

## Trusted clock inputs and local preflight

`TrustedClockGuarantee(error_us, valid_from_us, valid_until_us)` is in-process
runtime metadata, not a wire field. All three values must be genuine integers
in the signed range above; error is nonnegative and the validity window ordered.
Both local samples and their full uncertainty must fit that window, without
regression. The guarantee must cover offset, correlation, sampling, drift,
corrections and suspend behavior. A plausible sample or constructing this value
does not establish that guarantee. A live caller must establish its own source.

`timing_for` consumes already retained launch/binding metadata with **no I/O**.
It supplies the exact intent, a trusted project clock guarantee and the earliest
and latest actual expiry in UTC nanoseconds, or two nulls for withdrawal. Resolve
this from the same immutable local binding used by apply/inspection; never from
caller-supplied bounds or a freshly computed duration. The owner must serialize
that association with provider CAS, operation deduplication and retirement.

Before a grant or renewal reaches apply, the earliest expiry rounds down and
the latest up to microseconds. The earliest must remain live past the host's
latest possible current time; the latest must not exceed the approved deadline
or the host guarantee's validity. The shortfall from approval to conservative
earliest expiry uses the shared `grant_operations._clock_tolerance` rule. That
helper owns the validated bound calculation and absolute two-second cap;
invalid or unavailable tolerance, including `None`, refuses before dispatch.
The base helper returns `min(2_000_000, 2 * (host_error_us + project_error_us))`.
Its representation-loss refinement permits at most one additional microsecond
in total, inside that same absolute cap. Both use the shared entry point;
the transport adds no allowance and needs no further code or wire change.
Beyond the shared tolerance, reject before local dispatch. Already applied narrower remote
evidence can still be inspected for withdrawal, without effective confirmation.
Duplicates retain their original deadline. Return the conservative expiry in
both `accepted.expires_at` and `effective_expires_at`, never the longer approval.

Missing/invalid current clock assurance refuses grants and renewals with
`clock_bound_unavailable`, before dispatch. An explicitly authorized withdrawal
pinned to the same trusted grant, launch, operation and conditional version may
reach apply once under existing deduplication without UTC. It does not recalibrate
or extend the retained monotonic expiry. With no trusted UTC, inspection does no
provider work and the withdrawal receipt is `unconfirmed`, with null evidence.
Even a closed response with a matching nonce is discarded; no synthetic UTC or
replayed closure can acknowledge it. Effective grant access is never claimed
during withdrawal. The project keeps the intent pending and recovers through
explicit authorized withdrawal, without an automatic retry.

## Delivery, budget and compatibility

Each explicit attempt sends one service request and at most one runner request,
with at most one injected indexed lookup and zero session writes or workspace
host calls. The lookup and launch-owner implementations here are fixtures; no
database or project persistence is introduced. The local owner may inspect before
a conditional change and validate its result. After ambiguous delivery, callers
may explicitly inspect the same command once, without resending or polling.
The launch receiver dispatches `inspect` only to
`inspect_sandbox_network_change`; an older injected owner without that method
returns `unsupported`. It never falls back to the owner's apply callback.
Only an explicit `apply` reaches that callback; any other action is rejected
before dispatch. An owner's `rejected` result must prove refusal before mutation
in that call. An error after possible application remains `unconfirmed`, even
when subsequent evidence is malformed or cannot be validated. Neither result
proves that an earlier call did not apply.
In particular, `NotImplementedError` from apply remains unconfirmed because
mutation may already have occurred. Positively detected capability absence,
preflight nonimplementation and an unimplemented inspection stay unsupported.

There are no automatic retries, redirects, rerouting, local-host fallbacks or
saved callers. Cancellation propagates without an acknowledgement; tunnel
cancellation is best effort and cannot prove non-delivery. Lost, late, stale,
malformed, replaced or uncertain apply replies remain unconfirmed. Explicit
HTTP 404/405/501 responses mean unsupported service by this protocol: a missing
route, disallowed method or unimplemented handler must refuse before mutation.
Ingress must uphold that promise; an ambiguous gateway response cannot stand in
for a pre-dispatch refusal. Missing runner/provider capabilities and preflight
nonimplementation likewise remain unsupported, distinct from rejection.
An exception after sending, including `NotImplementedError` or
`UnsupportedNetworkChangeVersion`, does not prove that apply was refused.
Those failures, including mid-stream exceptions and a 200 response with an old
or unknown reply/echo version, leave apply unconfirmed with no evidence.
Inspection reports unsupported for those protocol/nonimplementation failures;
it never falls back to apply. No mixed-fleet rollout depends on new peer support.
JSON decoder recursion failures are normalized to `ValueError`: malformed
ingress fails before lookup or dispatch, and a malformed reply remains
unconfirmed without an additional request or mutation.

## Review and validation

`tests/planes/test_network_changes.py` uses real frame/registry/transport code,
an in-memory service transport and one injected launch-owner contract fixture.
Concurrent pod journeys check each attempt's receipt and bounded delivery work.
Coverage includes canonical default-workspace matching, foreign-tenant refusal,
launch rejection, replacement, capability absence, lost response, post-apply
exception uncertainty, cancellation, interval edges/rounding, expiry narrowing,
lost UTC and uncertain closure. Owner deduplication, history capacity and CAS
remain injected-owner obligations; fixture counters do not prove their
production enforcement or establish a production clock guarantee.
Literal frozen version 2 request/reply examples independently specify every
envelope and nested intent field. Tests compare complete encoded messages and
decode the examples in both directions for HTTP and TCP, apply and inspect,
with a nonzero project acknowledgement fence distinct from the expected version.
The prior historical-peer comparison is local evidence only; committed tests
require no Git objects, historical code or network access. The existing in-memory
scenario remains the transport boundary; no additional service or shared test
helper is needed. Malformed request and reply regressions stay within the
existing byte limit and verify phase-specific failure behavior.
Unsafe-timing rows start with an accepted baseline, then change only the named
guard. Shortfall refusals exceed the sub-cap tolerance by two microseconds or
the absolute two-second ceiling by one microsecond, so they remain meaningful
with either shared-helper merge order. Upper-deadline overruns still refuse.
Distinct nonzero host/project bounds also admit a shortfall requiring both
bounds and refuse excess shortening; reusing either bound cannot pass both
rows. Invalid host, project and retained project guarantees refuse before apply.
Pending-operation changes retain the matching attempt/action to test intent
matching independently of nonce replay. Replayed replies and stale requests
retain separate checks, while conservative expiry and short observed evidence
retain dedicated coverage.
Schema, clock, action, capability and old-peer refusal matrices remain explicit
because their distinct ingress and evidence boundaries must fail closed. The
fixture's provider-policy examples are not counted as production-policy proof.

Run `uv run --no-sync pytest --confcutdir=tests/planes
tests/planes/test_network_changes.py --reruns 0 -n 0`. The configuration boundary
keeps unrelated global process/database fixtures out of this isolated scenario.

Before activation, separately review managed service identity/RPC mapping, trusted
launch lifecycle registration, provider enforcement/UTC evidence export and the
project acknowledgement bridge. Existing grant operations accept local bindings
and observations or a trusted `TrustedGrantConfirmation`, not an unverified
portable receipt; their authority contract remains unchanged.
Schema, flags, admission, production callers and launcher registration are
separate work. No production permission or expiry behavior changes in this slice.

## Recovery compatibility and proposed binding mapping

Keep the complete original project `NetworkIntent`, including
`last_acknowledged_version`, in trusted call context. Map its six wire fields
through `project_intent_to_wire` before delivery. An initial explicit delivery
maps to `apply`; `apply_pending(..., retry=True)` must map to
`inspect` with the unchanged intent and a new attempt ID. The latter reaches
the launch owner's inspection method once and cannot invoke its apply callback.
Both an absent saved command and an older owner remain unconfirmed after that
read. A new delivery is never inferred from failed or inconclusive inspection.

At the real launch owner, resolve and retain the original local
`TrustedHostBinding`; delegate to the local apply or inspection method there.
The current binding's `bound_expires_at` is a nominal UTC deadline; the local
operation verifier widens it by the trusted host and project clock bounds.
It is not itself the conservative earliest expiry required on the wire.
Export `accepted.expires_at` only from a validated retained expiry window,
rounded down, with matching fresh local observations. Missing attestation cannot
confirm a grant. For clipped expiry, retain the
original intent in `reply.request` and report the actual deadline in `accepted`
and `effective_expires_at`. This is observed narrower enforcement, never proof
of the longer requested permission. Never copy the requested expiry into an
attestation to make it match, or recreate a deadline on retry.

For conflicted withdrawal recovery, the project captures the current revision,
pending operation and original approval before one explicit proof inspection.
Only a fresh, trusted original-approval observation can supply
`TrustedRevokeEvidence(revision, pending_operation, approval, observation)`.
An independently authorized `recover_revoke` command supplies the expected
revision, `expected_pending_operation` and exact `expected_provider_version`.
It creates a new conditional revoke intent; it never retargets an old retry.
The existing project CAS must reject superseded pending operations and late
proof. Read `GrantInspection.confirmation` and `pending_operation`; transport
`observed` is not project confirmation, effective permission or completed revoke.

The real remote bridge remains a separate project-plane proposal. The operation
API's `TrustedGrantConfirmation` requires the original project intent, resulting
version, verified provider state, earliest/latest expiry and trusted host bound.
A verifier must retain the original project intent and use it only after
validating the wire reply against the captured command, current project fences
and original approval. Never reconstruct project intent from host evidence or
synthesize `last_acknowledged_version` from `resulting_version`; only the project
operation's conditional confirmation may advance that acknowledgement fence.

The frozen wire carries conservative earliest expiry but neither latest expiry
nor the host clock bound. Its observation interval bounds observation time,
not expiry. An independently authenticated retained expiry window and clock
assurance are still required for portable confirmation. Do not treat the
observation interval as an expiry window, fabricate a zero-width expiry window,
or widen the already conservative earliest expiry as if it were the nominal
binding deadline. The source and association of that retained evidence require
separate review before integration; this follow-up adds no wire fields or proof
source. Local recovery still requires opaque binding identity and fresh local
observations, which a portable reply cannot reconstruct. No verifier, authority
decision, project write, route or additional lookup is implemented here. These
fixtures do not validate a production binding adapter.

Fractional monotonic deadlines also need consistent producer rounding margins.
Flooring a deadline and its UTC center separately can consume an extra
microsecond when shortening tolerance is already exhausted. The transport
still rounds the retained interval outwards and refuses excess shortening or
an expiry overrun before apply. It cannot restore discarded precision, enlarge
clock guarantees or reset a deadline; producer admission and evidence export
must agree before integration. Representation-loss policy lives in the shared
helper; this module does not define a second allowance or change producer rounding.

## Managed mapping handoff

The upstream implementation is private HTTP/JSON at
`/internal/v1/sandbox-network-changes`, then framed HTTP on the runner tunnel;
the required unadvertised runner capability is `sandbox_network_change_v2`.
Service authentication precedes parsing, including old-version refusal.
`AuthenticatedProjectService` is trusted workspace/project ingress context,
not something constructed from unverified routing headers or request JSON.
The committed host ID is the routing key; it confers no authority. Plane all
invokes the same receiver in process with the same trust checks.

Request fields are `version` (2), `attempt_id` (1..256 characters), `action`
(`apply`/`inspect`) and `intent` (the six-field `WireNetworkIntent` above). Reply
fields are `version` (2), the full echoed `request`, `outcome`, and nullable
`evidence` (omitted evidence also defaults to null). Evidence fields are
`accepted`, `resulting_version`, `observed_earliest`, `observed_latest`,
`remaining_access`, `effective_expires_at`, and `affected_traffic_stopped`.
Both version envelopes must be explicit JSON integers on the HTTP boundary.
All object fields are strict; extra fields, malformed/missing/reversed intervals,
nonintegers, nonce mismatches and unrelated accepted commands cannot confirm.
Keep the complete nested intent types and their existing limits; do not reduce
the target to host/session IDs or discard HTTP rules or named TCP restrictions.

Map an authenticated old-version request refusal to unsupported/UNIMPLEMENTED;
the unmounted receiver raises `UnsupportedNetworkChangeVersion`. Authentication
failure raises `PermissionError`; oversized or malformed ingress raises
`ValueError`/validation errors. The client maps explicit HTTP 404/405/501
pre-dispatch refusals to `unsupported` and 401/403/422 to `rejected`. Other
statuses, oversized or malformed replies, transport errors and timeouts stay
`unconfirmed`. A post-send nonimplementation/version exception or unsupported
reply version is `unconfirmed` for apply and `unsupported` for inspect; it is
not a positive pre-dispatch UNIMPLEMENTED refusal. Cancellation
propagates without acknowledgement. A failure before apply dispatch can be
rejected; after possible mutation, lost clock trust or inconsistent evidence
stays unconfirmed. No error implies permission was removed in an earlier call.

Preserve operation ID and full intent across both actions. Every new explicit
call must have a fresh attempt ID, echoed exactly by its reply. The transport
compares the expected current call; it does not maintain a historical nonce
registry or generate caller nonces. Duplicate delivery is deduplicated by
operation ID at the launch owner, never by a session pod. No automatic resend,
polling, redirect, downgrade or fallback is permitted.

Neither clock error nor guarantee validity is transmitted in request or evidence.
The later verifier needs an independently validated host-clock assurance tied
to the authenticated exact host/runner/launch lifetime, obtained from trusted
launch/runtime control metadata already available at the integration boundary.
Do not trust an agent or arbitrary numeric bound in a reply. The source and
managed propagation of that assurance are **not implemented or established by
this slice**; choosing a verified assurance reference versus trusted injected
metadata remains an integration decision. Without such a source, live callers
must refuse grant confirmation. No new lookup or assurance RPC is added here.

Any proto numbering, enum numbers, explicit union tags or timestamp conversions
are proposed managed mappings, not part of this HTTP implementation. Preserve
nullable-versus-required expiry: null intent expiry means withdrawal. JSON
workspace IDs are nonnegative Python integers without an explicit upper bound;
mapping them to a fixed-width proto integer would introduce a new constraint.
The later project verifier owns equal-or-shorter effective acknowledgement
within the clock tolerance and must report conservative expiry. This module
adds no acknowledgement authority, durable intent, storage or live registration.
