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

A launch owner supplies a paired UTC/monotonic anchor, a finite nonnegative
`max_skew`, and an absolute monotonic `valid_until`. The injected clock and provider
must use the same host monotonic domain. For every instant in that launch window,
project UTC must differ from anchor UTC plus elapsed host monotonic seconds by at
most `max_skew`. This bound includes project/host clock offset, sampling duration,
rate error, corrections and suspend behavior. Paired injected clock samples must
also satisfy that bound. Hosts without that guarantee must refuse construction;
observing plausible samples alone cannot prove synchronization. No remote
monotonic reading or command-supplied clock claim establishes trust.

The effective local deadline is anchor monotonic plus the original UTC deadline
minus anchor UTC, minus the full skew allowance, rounded conservatively downward.
It can shorten a grant by the trust allowance; it can never extend its original
UTC lifetime. The provider's duration limit also caps that deadline, computed once
at initial binding. Deadlines outside the valid correlation window are refused.
The original intent and host change are retained unchanged for retries, including
first delivery after a delay and retries after a lost reply. Neither delivery nor
retry creates a fresh duration. Clock errors, regression, excessive skew or launch
window expiry retire the adapter. Samples bracket the single provider call;
stale or foreign-clock observations cannot confirm. Expiry is checked again after
provider calls, so a change that completes after its deadline cannot confirm.

## Lifetime and ambiguity

The adapter retains at most 32 approval mappings and 32 withdrawal mappings for
its single registered lineage, with bounded delivered/shortened operation sets.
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
clears history on the next explicit call. No timer or registry retains adapters.

No reply is cached as success. The first delivery invokes `change` once and uses
only that returned observation. Every subsequent delivery of the operation invokes
`inspect` once, including after an exception or lost reply, and cannot mutate.
Conflicting reuse of the operation ID is refused throughout the grant lifetime.
No attempt polls or combines a mutation with an additional provider inspection.
Provider-internal grant snapshots are distinct from that one explicit inspection.
A lost reply, timeout, unsupported provider, unknown closure state or mismatched
version leaves confirmation pending. A later authorized explicit inspection may
resolve an exact accepted change; a command never applied stays pending.
Temporary overlapping grants remain finite access and cannot confirm revocation;
separately authorized, nonexpiring baseline access remains distinct under the existing confirmation
contract. The adapter does not merge or synthesize effective-access evidence.

`TrustedHostBinding.bound_expires_at` attests the mapped project-time deadline,
including provider caps and clock uncertainty, at the project's datetime precision.
The attestation is no later than the earliest expiry within the trusted skew bound.
It never replaces a shorter deadline with the requested longer one. Exact clock
fixtures use zero skew because both injected clocks are known to coincide.
Project operations require exact deadline equality before approval dispatch and
confirmation. A cap or non-exact clock attestation therefore refuses that dispatch;
it cannot acknowledge the original longer approval. Already-applied shorter access
can still be inspected and withdrawn without claiming full-duration approval.

## Conditional withdrawal recovery

`inspect_sandbox_network_change` makes one read against the exact saved binding,
including the original approval after a withdrawal has fenced further grants.
It returns the actual provider observation rather than fabricating proof or hiding
shorter access. It never mutates, even if application was never observed. Expired
approvals remain inspectable; their observation cannot confirm expired access.
Project retries use `apply_pending(..., retry=True)` so superseded operations are
filtered before host work. Callers read `GrantInspection.confirmation` and
`pending_operation`, not receipts as evidence of access or completed closure.

A caller can wrap the real original-approval observation in `TrustedRevokeEvidence`
with the current revision and pending operation. Project-owned `recover_revoke`
rechecks current authority and creates a new conditional withdrawal at the observed
version. The adapter permits that new withdrawal within its separate capacity;
it never rewrites or retries the old mutation. Original generation, destination,
request, receipt history and deadline remain unchanged. Late revision/pending
proof and mismatched bindings are refused. Unresolved traffic retirement remains
pending or unknown until a fresh exact withdrawal observation and acknowledgement.

Recovery proof currently requires the original approval to remain live. Natural
expiry of an already-conflicted withdrawal removes access but does not authorize
its acknowledgement or a new correction; that operation stays unconfirmed. A
fresh withdrawal from an approved, unconfirmed lineage can use the current expired
grant version. This adapter does not expand the project's expired-proof semantics.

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
