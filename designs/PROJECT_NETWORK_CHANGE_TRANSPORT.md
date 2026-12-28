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

Version 1 carries the existing `NetworkIntent`, a bounded attempt ID and `apply`
or `inspect`. Each explicit attempt must use a new attempt ID while preserving
the intent. The wire limit is 128 KiB; identifiers, rules and route fields also
have fixed bounds. HTTP/JSON between planes becomes framed HTTP on the existing
runner tunnel. Neither endpoint is registered by this module. An all-in-one
deployment can explicitly invoke the same session receiver in process.

Only trusted runner dispatch may supply the launch context to the injected
launch receiver. Its owner must bind the exact provider capability and local
generation, deduplicate operation IDs atomically for the entire grant lifetime,
reject conflicting reuse and retain bounded history without eviction. State
belongs at that shared launch owner, never in a session pod. The owner must
preserve the earlier of the original deadline and provider limit across retries,
refuse elapsed deadlines and retire before replacement. This slice supplies a
Protocol and contract fixtures, not another local provider adapter.

The reply echoes the request and reports `observed`, `unsupported`, `rejected`,
`no_tunnel` or `unconfirmed`. Observed evidence includes the accepted intent,
resulting version, UTC observation/expiry and effective access/closure evidence.
Opaque Python generations and host monotonic times never cross the wire. The
launch owner must validate fresh local observations and clock correlation before
exporting conservative UTC values. Unsynchronised clocks may refuse confirmation.
The project validates fresh exact evidence against its still-current intent and
separately rechecks current authority. Shorter accepted expiry is reported but
cannot acknowledge the original longer permission. A receipt is no traffic grant.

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

There are no automatic retries, redirects, rerouting, local-host fallbacks or
saved callers. Cancellation propagates without an acknowledgement; tunnel
cancellation is best effort and cannot prove non-delivery. Lost, late, stale,
malformed, replaced or uncertain replies remain unconfirmed. Old service 404,
405, 501/UNIMPLEMENTED and missing runner/provider capabilities are unsupported,
distinct from rejection. No mixed-fleet rollout depends on new peer support.

## Review and validation

`tests/planes/test_network_changes.py` uses real frame/registry/transport code,
an in-memory service transport and one injected launch-owner contract fixture.
Two simulated pods share that owner and apply a duplicate only once. Coverage
includes tenant/launch rejection, replacement, capability absence, lost response,
cancellation, expiry narrowing, conflicting reuse, bounded history and uncertain
closure. These fixtures do not prove production provider enforcement.

Run `uv run --no-sync pytest --confcutdir=tests/planes
tests/planes/test_network_changes.py --reruns 0 -n 0`. The configuration boundary
keeps unrelated global process/database fixtures out of this isolated scenario.

Before activation, separately review managed service identity/RPC mapping, trusted
launch lifecycle registration, provider enforcement/UTC evidence export and the
project acknowledgement bridge. Existing grant operations accept local bindings
and observations, not these portable receipts; that contract remains unchanged.
Schema, flags, admission, production callers and launcher registration are
separate work. No production permission or expiry behavior changes in this slice.

## Recovery compatibility and proposed binding mapping

The immutable `NetworkIntent` and wire version remain unchanged. An initial
explicit delivery maps to `apply`; `apply_pending(..., retry=True)` must map to
`inspect` with the unchanged intent and a new attempt ID. The latter reaches
the launch owner's inspection method once and cannot invoke its apply callback.
Both an absent saved command and an older owner remain unconfirmed after that
read. A new delivery is never inferred from failed or inconclusive inspection.

At the real launch owner, resolve and retain the original local
`TrustedHostBinding`; delegate to the local apply or inspection method there.
Export `accepted.expires_at` only from the actual deadline attestation in
`TrustedHostBinding.bound_expires_at`, with matching fresh local observations.
Missing attestation cannot confirm a grant. For clipped expiry, retain the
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

The real remote bridge remains a separate project-plane proposal. Its current
local API requires `TrustedHostBinding` and `NetworkGrantObservation`, including
opaque object identity and host-local clock values. A portable reply cannot be
decoded into those trusted values. Review an authenticated portable-proof
verifier bound to the captured project fences and original approval before
connecting acknowledgement or recovery. No such verifier, authority decision,
project write, route or additional lookup is implemented here. The launch owner
must separately validate deadline attestation and inspection-only behavior;
these fixtures do not validate a production binding adapter.
