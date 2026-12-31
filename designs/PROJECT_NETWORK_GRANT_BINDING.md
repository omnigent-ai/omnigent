# Inactive launch grant binding

`LaunchGrantAdapter` is an explicitly constructed, local adapter for one immutable
project grant lineage and exact launch destination. Nothing registers or calls it
in production. It adds no network transport, storage, background work, migration,
flag or activation. Additional WHS calls are **0/minute**. Project operations retain
all authority decisions and project writes; the adapter reuses `change_confirmed`
for enforcement evidence. The service-authenticated transport remains separate.

The trusted launch owner constructs `LocalGrantTarget` from its own launch state:
workspace/project/grant key, durable sandbox launch ID and generation,
host/runner/session IDs, exact capability and destination, local sandbox ID, and
that sandbox provider's opaque generation and maximum grant duration. The limit
comes from trusted provider configuration; the capability interface does not
advertise it. `LaunchIdentity` must identify exactly this sandbox lifetime,
including when a session is reused. The local sandbox ID
is an association asserted by the launch owner; the command has no separate local
sandbox ID field. It cannot establish or replace that association. Equality of the
complete trusted destination checks both HTTP versus named TCP transport and the
entire capability, including HTTP methods/paths and named route identity.

Only an authenticated boundary may deliver a committed `NetworkIntent`.
Constructing a command or a `TrustedHostBinding` is not authentication. The adapter
never obtains its generation from either: it constructs the host change using
only its registered target. The supplied binding must match that locally resolved
change, and fresh provider evidence must match its generation, exact launch,
destination and conditional version. The adapter implements the in-process method
shape, with no service registration, routing or authenticated remote endpoint.

## Clock contract

No host UTC bound is guaranteed by the current live environment. An owner with no
explicit guarantee supplies `correlation=None`. Grant and renewal binding then
refuse with `host_clock_guarantee_unavailable` before capability lookup or grant
dispatch. The adapter does not infer zero, query an OS estimator, sample a real
clock or borrow a command's claimed bound. A live caller must establish its own
validated guarantees before using this inactive draft.

A trusted `LaunchClock` contains a paired UTC/monotonic anchor, finite nonnegative
host `max_skew` and an exclusive monotonic `valid_until`. The provider and injected
clock share one monotonic domain. Throughout the window, true UTC differs from
anchor UTC plus elapsed monotonic seconds by at most `max_skew`. The owner must
include sampling, offset, drift, corrections and suspend behavior in that bound;
plausible samples alone cannot prove it. Missing, invalid or out-of-window trust
never permits a new grant. Clock failure permanently fences grants for that owner;
only explicit launch retirement clears its binding history.

`LaunchClock.project_clock_bound_us` is a separately supplied, validated integer
project guarantee, never an agent input. Missing project trust refuses grants with
`project_clock_guarantee_unavailable`; malformed bounds are refused. Host uncertainty
is exposed as `host_clock_bound_us`, rounded upward to integer microseconds from
the exact supplied binary number. Zero is valid only as an explicit guarantee,
as in controlled aligned-clock fixtures. Missing/lost host trust cannot export a
zero bound or UTC proof.

Deadline arithmetic uses exact rational values for binary clock inputs and integer
UTC microseconds for datetime inputs. The host deadline is the earlier of the
approved deadline mapped with the full host and project uncertainty subtracted,
and the initial provider duration limit. Conversion to a monotonic float rounds down only when
needed. Thus aligned exact deadlines remain exact, while the host never extends
approved access. The conservative earliest UTC expiry is floored to microseconds;
even submicrosecond shortening cannot become an equal longer attestation.

Local admission permits shortening only within
`min(2_000_000, 2 * (host_clock_bound_us + project_clock_bound_us) + 1)` microseconds.
The shared `grant_operations._clock_tolerance` supplies one total microsecond for
representation error, inside the provisional two-second cap. It does not increase
either trusted clock bound or permit an expiry later than approval. Beyond that bound,
local binding refuses with `deadline_outside_tolerance` before dispatch. The expiry
must still be live conservatively and inside the guaranteed window. Retried or
delayed deliveries retain the first deadline and provider cap; no duration resets.
Unexpected shorter provider replies after possible application remain pending,
not pre-dispatch refusals. An unrelated accepted command cannot be rebound into
proof of the original operation; explicit authorized withdrawal is the safe path.

`export_observation_interval(intent, binding, observation)` is pure: it performs no
clock read, provider call, registration or project write. It accepts only the last
actual provider object captured on that owner call, with the saved original binding,
exact launch/destination/generation, accepted command/version and deadline. Copying
an observation or presenting another binding does not establish provenance. This
private retention check is not a remote identity credential.

The exported `TrustedUtcObservation` contains integer UTC epoch microseconds:
`earliest_us` rounds the observation interval down, `latest_us` rounds it up,
`expires_at_us` is the conservative earliest actual grant expiry, `latest_expiry_us`
is its latest bound (both None for withdrawal), and `host_clock_bound_us` is the
explicit host guarantee rounded up.
Outward rounding includes negative epochs. Exported clock data does not confirm
access or traffic closure. A consumer must establish its own project clock bound,
validate freshness and still-live expiry, and apply current authority and exact
operation checks. The local integration tests add the explicit project uncertainty
to the host expiry interval before constructing a trusted confirmation. No wire
encoding or live exporter is implemented.

## Lost UTC and ambiguous outcomes

An explicitly authorized conditional withdrawal retains the exact target,
generation, operation ID and version and can execute once without usable UTC.
It cannot create access or change the old monotonic expiry. Without UTC proof its
remote receipt stays pending, even when the actual provider reports closed traffic.
Preparing withdrawal checks for known clock loss before exposing the binding.
Project operations reserve a pending receipt before one untimed dispatch; repeated
delivery returns that receipt without another dispatch or inspection. Direct owner
retries only inspect. Cached/stale closed replies never acknowledge the withdrawal.
Project inspection continues to report no effective grant and pending/unknown
closure. This is the pending-receipt option, not synthetic UTC.

A `GrantBindingError` describes local refusal of the current attempt; it never
proves that an earlier delivery was rejected. Once the provider may have mutated,
provider exceptions, reply validation failures, expired deadlines or lost clock
trust return an unknown outcome (None), not a pre-apply error. UTC proof is refused
when clock validation fails; an actual conditional removal observation may still
be retained without it. There are no automatic retries or inspections.

## Lifetime and ambiguity

The adapter retains at most 32 approval mappings and 32 withdrawal mappings for
its single registered lineage, with a bounded delivered-operation set.
Withdrawals have separate capacity so approvals cannot exhaust recovery slots.
Identifiers are limited to 256 characters and conditional versions to signed
64-bit range. Reusing an operation with different
content or a request ID for another approval is refused. History is not evicted to
regain capacity. Resolving revocation fences all approval replays, even if revoke
arrives before its prerequisite change. A fresh project-plane decision is needed
to resolve a stale conditional version; this adapter does not rebase commands.

The launch owner must call `retire()` and drop the adapter before replacing or
ending the sandbox/runner/session binding. Retirement serializes with calls and
clears its history; there is no rebinding or recovery of host generations across
lifetimes. An observed provider replacement also retires it. Correlation expiry
fences grants while retaining the exact withdrawal history until launch retirement.
No timer or registry retains adapters.

A failed candidate claim leaves both the original controller and the candidate's
existing controller intact. It does not retire the original launch. If the trusted
owner has retired that launch, it must retire its adapter and close the old provider
independently of candidate claim success; retiring the adapter alone does not close
enforcement. A successful replacement still requires a fresh, unclaimed generation.

The provider owns one approval per destination. Distinct project grant IDs are not
independent provider lease IDs: identical host commands alias the same approval,
while a different deadline at the old version fails its conditional write. The
trusted launch owner must retain one grant lineage for that provider destination.
This adapter supplies no cross-lineage registry or per-approval control. Independent
temporary approvals and nonexpiring baseline rules keep their existing semantics.
An unapproved or denied renewal never changes the original provider deadline; the
original approved request remains withdrawable at its acknowledged version.

No reply is cached as success. The first delivery invokes `change` once and uses
only that returned observation. Every subsequent delivery of the operation invokes
`inspect` once, including after an exception or lost reply, and cannot mutate.
Conflicting reuse of the operation ID is refused throughout the grant lifetime.
No attempt polls or combines a mutation with an additional provider inspection.
Provider-internal grant snapshots are distinct from that one explicit inspection.
A lost reply, timeout, unsupported provider, unknown closure state or mismatched
version leaves confirmation pending. A later authorized explicit inspection may
resolve an exact accepted change; a command never applied stays pending.
After a failed lifecycle notification, a direct provider retry of the entire
accepted command may resend that notification without another grant mutation.
An adapter retry only inspects; it cannot repair notification delivery by resending
the mutation. Same-version commands with a different expiration or grant/revoke
operation are not exact retries. Rejected conditional writes can still notify the
enforcement owner, so writer-attempt counts distinguish them from exact retries.
Temporary overlapping grants remain finite access and cannot confirm revocation;
separately authorized, nonexpiring baseline access remains distinct under the existing confirmation
contract. The adapter does not merge or synthesize effective-access evidence.

`TrustedHostBinding.bound_expires_at` carries the nominal UTC center of the actual
monotonic deadline, floored to microseconds, with a separate explicit
`host_clock_bound_us`. Project operations combine it with their own bound and reuse
`compare_grant_expiry` before local dispatch and acknowledgement. Planned clipping
inside tolerance can be confirmed at the conservative earliest expiry, never the
longer approval. The pure export retains the exact host interval; the local nominal
window can be a microsecond more conservative because its uncertainty rounds up.
Unexpected provider clipping that no longer matches the accepted command stays
unknown after possible application; it cannot be reported as pre-apply rejection.

Only `GrantRecord.last_acknowledged_version` supplies the next project version.
An authenticated reply confirms the exact intent and conditional version through
one authorized lookup and receipt mutation, without a separate provider version
read. The tests leave the provider version in project context at its initial value;
they never refresh it from a host snapshot. Late replies cannot acknowledge a
superseding withdrawal, and duplicate receipts cannot extend permission.

## Conditional withdrawal recovery

`inspect_sandbox_network_change` makes one read against the exact saved binding,
including the original approval after a withdrawal has fenced further grants.
It returns the actual provider observation rather than fabricating proof or hiding
shorter access. It never mutates, even if application was never observed. Expired
approvals remain inspectable; their observation cannot confirm expired access.
Project retries use `apply_pending(..., retry=True)` so superseded operations are
filtered before host work. Callers read `GrantInspection.confirmation` and
`pending_operation`, not receipts as evidence of access or completed closure.

A retired adapter raises `GrantBindingError("retired_binding")` before dispatch.
An untimed withdrawal may already have a project-owned pending receipt reserved
before that local refusal propagates. Its exact replay returns that receipt;
neither outcome proves closure or permits reapproval. The launch owner must still
close provider enforcement independently.

`export_revoke_evidence` is a pure removal-only export of the retained, actual
original-approval observation with the current revision and pending operation.
It validates the same original binding, launch, generation, accepted command and
version as the UTC export. It can supply conditional removal evidence without UTC,
but cannot attest permission or acknowledge closure. Project-owned `recover_revoke`
rechecks current authority and creates a new conditional withdrawal at the observed
version. The adapter permits that new withdrawal within its separate capacity;
it never rewrites or retries the old mutation. Original generation, destination,
request, receipt history and deadline remain unchanged. Late revision/pending
proof and mismatched bindings are refused. Unresolved traffic retirement remains
pending or unknown until a fresh exact withdrawal observation and acknowledgement.

Recovery proof currently requires the original approval to remain live. Natural
expiry of an already-conflicted withdrawal removes access but does not authorize
its acknowledgement or a new correction; that operation stays unconfirmed. A
fresh withdrawal from an approved, unconfirmed lineage still uses the stored
acknowledged version, not the expired host version. It can fail that host version
fence and remain pending even though access is off. This adapter does not expand
the project's expired-proof semantics or invent a version acknowledgement.

The focused tests reuse the local provider's HTTP origin/proxy/client and named
TCP broker/socket scenarios. They drive committed project operations through the
adapter and `LocalNetworkControlProvider`, including held live traffic and actual
closure, owner replacement, cross-sandbox isolation, delay, duplicate delivery and
loss of a reply after application. A retry counts exactly one provider inspection
and forbids another writer call. Existing provider matrices retain HTTP/2 and other
provider-specific cases. Unit matrices retain clock and binding refusals without
opening sockets. No existing provider or command interface is changed here.

The recovery regressions create host version 1 versus project version 0 through
message ordering: a withdrawal is committed at version 0 before the delayed
approval reaches the owner. They do not overwrite project versions. A stale
withdrawal fails, the adapter supplies real proof, and one newly authorized
conditional withdrawal closes the gate before its deadline. Held HTTP and TCP
streams prove that closure stays unconfirmed while actual retirement is pending.

## Local execution limits

HTTP provider calls belong on the proxy's serving loop. TCP mutations and teardown
can wait for the broker condition and must run off the host event loop; a launch
owner must also bound listener cleanup. The TCP admission callback uses a try-lock
on grant state to avoid opposite lock-order waits. Contention fails closed and can
tear down otherwise authorized optional traffic; it is not a reliable revocation
receipt or a guarantee against connection disruption.

HTTP closure tracking requires a supported transport close-waiter. Unsupported
waiters retain unknown closure for the destination and emit a debug traceback per
tracking attempt. Retained unknown state is bounded, but enabled debug output can
still incur formatting and logging cost on each attempt. No polling or recovery
loop is added by this adapter.

## Remaining integration boundaries

Natural expiry can advance the host version without advancing the stored project
acknowledgement. The current recovery proof requires a live original approval;
expired host evidence cannot finalize the pending withdrawal. Access is off but
closure remains unconfirmed. Resolving this needs a separately authorized project
contract for conditional removal evidence after expiry, not a live version lookup
or a fabricated approval acknowledgement.

The trusted confirmation value carries an expiry interval, not the observation's
UTC interval or a provenance credential. A future authenticated verifier must use
the owner's export and its own clock guarantee to validate freshness and origin.
Conditional removal proof likewise requires a fresh owner read; revision and
pending-operation fences alone do not make a cached observation fresh. Host CAS
still rejects stale conditional versions.

Clock loss between binding and dispatch can leave an ambiguous outcome. The owner
never acknowledges it or repeats a mutation; a future boundary must carry the
post-dispatch clock disposition so the project can durably require withdrawal.
No current environment supplies the required host guarantee. This combined stack
tests local contracts only, with no live verifier, exporter or caller; activation
stays off.
