# MCP registry and gateway API

This is the implemented prototype contract for client authors and design partners.
It is not yet a stable plugin SDK. See the [architecture](MCP_REGISTRY_GATEWAY.md)
for component ownership, identity and request diagrams, and the
[walkthrough](../examples/mcp-registry/README.md) for administrator configuration.

The **registry** describes approved services. The **gateway** executes selected
tools with server-held credentials and existing session policies. Both run in
the Omnigent server. Local machines, remote hosts and sandboxes use the same API.

## Authentication and boundaries

All paths below include `/v1`; prepend any deployment base path. Browser requests
use the existing Omnigent login session. Runners use their existing server
authentication and session binding. An upstream provider token is not an
Omnigent API credential.

Catalog/account operations use the authenticated user. Session operations apply
the existing session permissions. Gateway calls use the authenticated caller
for service entitlements and credential ownership. Policy identity is separate:
direct calls use that caller; a verified runner uses the server-recorded turn actor.
A managed runner normally authenticates as the session owner, so an editor's turn
can use the owner's connected account subject to the editor's tool policies.
Generic grants are keyed by workspace, credential user and service.

Session selections contain a service ID, never its upstream URL or credential.
The picker stores selections separately from the agent bundle. Direct HTTP/stdio declarations retain their existing behavior.
An administrator approves destinations and tool allowlists. The catalog API
does not allow users to register arbitrary destinations.

## Runtime compatibility

No separate reader rollout is required. Picker/API selections use session labels
and leave stored bundles unchanged. Authored references are supported only as
inline `type: mcp`, `transport: registry` entries under `tools` in native
`config.yaml` (`spec_version: 1`). Older native parsers already skip MCP entries
without a URL or command, retaining ordinary HTTP/stdio declarations. Registry
sidecars and legacy agent-YAML references are rejected with migration guidance
before persistence. Legacy agents can still select services through the picker/API.

Older servers ignore these selections; they do not execute the new feature. A
mixed fleet remains able to read agent bundles, but managed MCP execution requires
a capable server and runner. Ignoring a reference never selects a fallback URL,
local command or different credential.
Downloads and source-preserving edits retain inline references. Rebuilding YAML
from an older typed spec omits fields that reader does not understand.

Registry references require `mcp_registry` in the host and runner hello
`capabilities` lists. Omitted tokens mean unsupported, independent of the version
string. The server returns HTTP 503 with `error.code: runner_capability_mismatch`
and an upgrade/restart message for known incompatible runtimes. This gate applies
only when session selections or the agent bundle (including nested agents) use
registry MCPs. It does
not change existing direct HTTP/stdio transport behavior.

Creation checks known runtimes before persistence; live MCP edits and runner
rebinding reject before changing their respective selections or runner binding.
Unbound authoring remains possible. Managed sandboxes are checked when their
execution host connects, and runner initialization/dispatch checks the actual
runner. Replica-local absence preserves existing offline/reroute behavior rather
than treating an unseen host as an old build.

## Catalog and account connections

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /v1/mcp-registry/services` | `limit` (default 50, max 100), `after` (previous cursor) | `200 {"data": [service, ...], "next_cursor": "tracker"}`; null cursor on the last page; only visible services, `Cache-Control: no-store`. |
| `PUT /v1/mcp-registry/services/{id}/connection` | `{"token": "personal-bearer-token"}` | `200 {"connected": true}`; `auth: bearer` only. |
| `DELETE /v1/mcp-registry/services/{id}/connection` | None | `200 {"disconnected": true}`; deletes generic OAuth/bearer grant and pending authorization. |
| `POST /v1/mcp-registry/services/{id}/test` | None | `200 {"tools": ["read_ticket"]}`; performs upstream discovery. |

Catalog order is ascending service ID. Pass `next_cursor` as `after` until null;
credential-status reads occur only for that page. Invalid limits return 422.
Settings and the launch picker follow the cursors to show the complete catalog.

Example catalog entry:

```json
{
  "id": "tracker",
  "title": "Work tracker",
  "description": "Read work tickets",
  "auth": "oauth",
  "connected": true,
  "tools": ["read_ticket"],
  "connect_provider": "mcp-tracker"
}
```

`auth` is `none`, `bearer`, `oauth`, `github` or `databricks`. `connected` means a
connection record exists and is not marked signed out (or auth is unnecessary), not
that all tool calls will succeed. With the default-off `mcp_grant_status_check`
feature flag on, the catalog also refreshes an OAuth grant whose access token has
expired, waiting at most 5 seconds; a refresh still running after that keeps the
stored state. With the flag off, the catalog reads stored metadata only: no grant
is decrypted and no provider is contacted. The test endpoint lists tools; it does
not prove invocation permissions.
No URLs, access tokens or refresh tokens are returned. Bearer tokens must be
nonempty, at most 16,000 characters and contain no whitespace.

Generic OAuth uses the shared connection routes:

| Method and path | Behavior |
| --- | --- |
| `GET /v1/connections/mcp-{id}/connect?return_to=/settings/mcp` | Redirect to configured authorization server with signed state and PKCE. Include a deployment base path in `return_to` if present. |
| `GET /v1/connections/mcp-{id}/callback?code=...&state=...` | Validate the current user and pending flow, exchange the code, save encrypted tokens and redirect with `mcp-{id}=connected` or `error`. |
| `GET /v1/connections/mcp-{id}/status` | `{"enabled": true, "connected": true, "connected_at": 1780000000}`; timestamp is null when disconnected. |
| `POST /v1/connections/mcp-{id}/disconnect` | Shared router compatibility endpoint, returns `{"disconnected": bool}`. |

Provider timeouts, malformed token JSON and invalid expiry values produce the
`mcp-{id}=error` redirect without logging provider response bodies or tokens.
The pending flow is consumed; start a new connection attempt to retry.

These routes exist only for configured generic OAuth entries. Prefer the registry
`DELETE .../connection` endpoint for disconnect: it also clears pending OAuth
authorization. Neither endpoint revokes the provider's grant. An already-authorized
call may finish, and an OAuth callback already exchanging its code can still save
a connection afterward. For `github`/`databricks`, manage the shared connection through
its existing provider routes/UI; MCP Settings links there.

Unknown/disallowed service lookups return 404. Unsupported connection operations
return 400; the test endpoint returns 400 for missing/invalid connection state and
502 for upstream failures. Schema validation normally returns 422. REST errors
use either FastAPI `{"detail": ...}` or the existing application
`{"error": {"code": ..., "message": ...}}` envelope.

## Select services for a session

Add `mcp_registry_services` to the existing `POST /v1/sessions` JSON request:

```json
{
  "agent_id": "your-agent-id",
  "host_id": "your-connected-local-host-id",
  "workspace": "/work/repo",
  "mcp_registry_services": ["tracker"]
}
```

For a managed sandbox, use the existing `host_type: "managed"` launch fields
instead of a local `host_id`/`workspace`. Selection is independent of host type.
Multipart uploads accept the same list inside JSON `metadata` alongside `bundle`.
JSON creation returns `201 SessionResponse`; multipart returns
`201 {"session_id": ..., "agent_id": ..., "agent_name": ...}`.

The list defaults to empty, has a maximum of 40 entries and adds to authored
tools. Unknown/disallowed IDs fail with 403 before persistence. Invalid IDs fail
validation (422 for JSON, 400 for multipart); custom-server name collisions return
409. Selections are stored atomically with the session and its launch overrides in
existing session labels (`omnigent.mcp_service.<id>`); no agent copy or schema
migration is required. `1` enables a service, `0` removes an authored default,
and an absent key leaves authored configuration unchanged. Use the MCP APIs to
change these reserved labels. Selection does not grant OAuth access. Existing
narrower tool restrictions remain in force.

Downloaded bundles retain their original literal placeholders. The server and
runner apply selections to the loaded spec without mutating shared caches.
Only the original `operator_authored` provenance permits environment expansion
at load time; selections never make installed/user/uploaded agents trusted.
Same-agent forks inherit selections; switching agents drops them.

A capable runner requests `GET /v1/sessions/{session}/agent/contents` with
`X-Omnigent-MCP-Selection: 1`. The response returns the ordinary bundle plus a
JSON map of selection labels in the same header. The runner applies it after
loading the bundle, including when the bundle version and cached directory are
unchanged. Ordinary downloads receive the original bytes without this header.
Resolved specs are cached per session. Dispatch revisions include a digest of
selection labels, so the next turn recovers even if the immediate cache-reset
request was lost. Without selections, revision strings keep their existing value.
Native relays refresh their tools in place, preserving the endpoint and local
authentication token cached by native policy hooks.

Existing sessions use the shared MCP declaration API:

| Method and path | Behavior |
| --- | --- |
| `GET /v1/sessions/{session}/agent/mcp-servers` | `200 {"object": "list", "data": [...]}`; requires session read access. |
| `POST /v1/sessions/{session}/agent/mcp-servers` | Attach `{"name": "tracker", "transport": "registry"}`; returns a summary. |
| `PUT /v1/sessions/{session}/agent/mcp-servers/{name}` | Update an existing selection using the same name; returns a summary. Remove then add to switch services. |
| `DELETE /v1/sessions/{session}/agent/mcp-servers/{name}` | Remove selection; returns 204 with no body. The account stays connected. |

Registry mutations require session ownership (or admin access), independently
of agent ownership; built-in agents can use managed selections. Named sub-agent
sessions use their authored MCP configuration and cannot add root-level selections. Custom HTTP/stdio
edits still require both session and agent ownership and a session-scoped agent.
The session agent response exposes `mcp_registry_editable` separately from
`mcp_servers_editable`. Registry additions also check service access. Removing a
selection remains available after the registry is disabled.

Connection overrides (URL/header/command/arguments) are rejected for registry
entries. The registry owns descriptions; selection requests do not change them.
Unknown fields (including `auth`) are ignored by the REST request model, so clients
must not depend on rejection of unsupported fields. Tool restrictions are authored
in the agent bundle, not edited by this API. The runner refreshes selections on
the next server-dispatched turn; a native client may still need a restart to
refresh its own cached tool list.

KMS-backed connections must fit within 4096 bytes after JSON serialization and
UTF-8 encoding, including both access and refresh tokens, unless the
`kms_envelope_writes` feature is on. While it is off (the default), oversized
credentials are rejected before encryption with an operator-facing message.
While it is on, they are envelope-encrypted with a KMS data key (see
`CREDENTIAL_STORE.md`), which also needs the `kms:GenerateDataKey` permission;
smaller ones keep the single `kms:Encrypt` call. See the
[reader-first rollout](FEATURE_FLAGS.md#kms-envelope-writes).
On MySQL/MariaDB, every cipher's final envelope must also fit the existing
TEXT limit of 65,535 bytes, checked before writing. Other databases retain their
existing capacity. Failed updates retain the previous grant.
OAuth connection failures return to the UI as sign-in errors, with the storage-limit
diagnosis in the server log. A refresh response that omits a refresh token or returns
null keeps the existing refresh token. Only a refresh the provider refuses with an
explicit `invalid_grant` error (HTTP 400 or 401) signs the account out: the grant
row is kept with a `signed_out_at` marker in its metadata, so the account shows as
disconnected until the user signs in again, while an older replica's unconditional
refresh write or a reconnect clears the marker. Other failures, including a bare
400 or 401 with no `invalid_grant` body, keep the grant connected. When the MCP
server returns HTTP 401 for an unexpired access token, the registry refreshes it once
without retrying the call, and concurrent rejections of the same token share that
refresh.

Server replicas share each refresh too. Before refreshing, a replica writes a
`refresh_claim` (a random id and an expiry 60 seconds out) into the grant's metadata
with a write that succeeds only while the metadata is what it read, so exactly one
replica claims it. Every connect and refresh save also writes a fresh `grant_id`,
so a reconnect's metadata never equals the grant it replaced and a stale claim
cannot land on it. The claimant saves the new tokens, or the signed-out marker for
a refused grant, and clears the claim with the same kind of write, shielded from
caller cancellation so a rotated refresh token is not lost. Other replicas re-read
the grant's metadata every half second, for up to 25 seconds, decrypting only once
the claim clears. A failed refresh clears its claim; a crashed replica's claim
expires. One token exchange is bounded at 30 seconds overall, inside the claim.

With the `mcp_grant_sweep` feature on, each server replica also checks stored
grants of the registry's OAuth services in the background, every
`grant_sweep_interval_s` seconds (default 900, at least 60), set at the top level of
the registry config. The feature is resolved per grant owner, inside that grant's
workspace scope. Each eligible grant gets one MCP `initialize`, which refreshes it
once on a 401, so a grant the provider refuses is marked signed out before anyone
opens the catalog. Grants are checked one at a time, paging connection keys in
bounded primary-key pages of 100 across workspaces and filtering providers in
code. Replicas start at a random point in the first interval and jitter later ones.
Before checking a grant, a replica writes `swept_at` into its metadata with the
same conditional write as a refresh claim, and skips a grant swept less than half
an interval ago or one with a live `refresh_claim`. So each grant gets about one
check per interval, however many replicas run.

A grant whose access token is still current is always probed. An expired grant is
refreshed only when it was really used — connected or executed, never probed —
within `grant_sweep_active_window_days` (default 7, at the top level of the
registry config; 0 never refreshes an expired grant in the background, and larger
values widen the window). Refreshing dormant grants forever would defeat provider
idle-expiry and conditional access and keep live credentials for users who no
longer use the service; proactive status matters for recently active users. Real
use stamps `last_used_at` in the grant metadata (at most hourly on execute), and
an expired grant outside the window is skipped without being marked swept, so it
is checked again after its next real use.

## Sessions the server creates

Two kinds of session are created for an owner rather than from the composer,
and both start with a saved selection:

- **Scheduled tasks** accept `mcp_services` on `POST /v1/scheduled-tasks` and
  `PATCH /v1/scheduled-tasks/{id}` (and the `sys_scheduled_task_*` tools), when
  `GET /v1/info` reports `scheduled_task_mcp_services`. When it is saved, the
  owner must be allowed to use each service and have connected any account it
  needs. It is stored on the task and stamped as `omnigent.mcp_service.<id>`
  labels on every session the task creates. `[]` clears it. Changing it makes a
  continue task's next run start a new session, as other session settings do.
  A task that starts each run from a copy of a session replaces the copy's
  selection with its own; with no services of its own, the copy keeps the
  source session's.
- **Independent workers** a session starts through `sys_session_create`
  inherit that session's selection when the request selects none of its own.
  The worker starts without it if a service is no longer usable by the owner,
  a name collides with a custom server in the worker's agent, the agent cannot
  be loaded to check, or the worker's host or runner lacks registry support.
  Child sessions and named sub-agents keep their own configuration.

A sandbox provider that configures MCP servers inside the sandbox at launch,
instead of through this registry, sets its own
[`SessionMcpSelection`](../omnigent/server/session_mcp_selection.py) as its
`ManagedSandboxConfig.mcp_selection`. It validates a list when an owner saves
it, turns a list into labels, and reads a list back from labels. The server
uses it only for sessions in that provider's sandboxes: a scheduled task that
runs in a new sandbox, and a worker in a new or existing sandbox of that
provider. Connected hosts, and providers that set none, use
`RegistryMcpSelection` and the registry labels above. A worker in a different
provider from the session that starts it inherits only services its own
selection accepts.

## Gateway requests and policy context

`POST /v1/mcp/{service_id}` is the per-service JSON-RPC endpoint. Use
`Content-Type: application/json`, normal Omnigent authentication, and the required
`X-Omnigent-Session-Id` header. This header supplies policy context, not authority:
the adapter validates session edit access, an active session, the selected service,
service entitlements and tool allowlists for the authenticated caller. Both this
endpoint and the legacy session MCP route use that caller's upstream account.
For policy attribution, a runner additionally presents its existing
`X-Omnigent-Runner-Tunnel-Token`, bound to the session's runner ID or trusted by
the operator's tunnel-token allowlist. Only this proof selects the server-recorded
turn actor; a caller-supplied actor field or unbound token cannot change identity.
It does not switch credential owners. Pending approvals bind both policy actor
and credential user.

This retains the existing sequential-turn attribution model. The turn label is
written when an event is forwarded; queued messages from different editors can
overtake attribution. Exact per-turn identity needs a turn-scoped protocol and is
not implemented. Per-editor upstream credential delegation is also not implemented.

The URL and execution backend are independent of sessions. The **Omnigent policy
adapter still requires a session**; calls without one return 422. This prototype
does not expose a sessionless execution path with weaker policy enforcement.
Delegated runner credentials can access `/v1/mcp`; this does not grant access to
catalog/account-management endpoints.

| Method | Parameters | Result |
| --- | --- | --- |
| `initialize` | `{}` | Protocol `2024-11-05`, tools capability and service-specific server info. |
| `notifications/initialized` | None | HTTP 202. |
| `tools/list` | `{}` | `{"tools": [...]}`; upstream names, filtered by registry and session allowlists. |
| `tools/call` | `{"name": "read_ticket", "arguments": {"ticket_id": "TEST-123"}}` | MCP text content and `isError`. |

Example request, with authentication supplied by the existing client:

```http
POST /v1/mcp/tracker
Content-Type: application/json
X-Omnigent-Session-Id: <session-id>

{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"read_ticket","arguments":{"ticket_id":"TEST-123"}}}
```

```json
{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"Ticket TEST-123: ready"}],"isError":false}}
```

`ProxyMcpManager` reads the selected registry references from the session's loaded
agent spec, discovers each service, and exposes `service__tool` to the harness.
It removes that namespace for the per-service wire request. Native Claude still
adds its relay prefix: `mcp__omnigent__service__tool`. Separate native service names
could use this same gateway; naming is independent of credential ownership.

`McpPolicyAdapter` wraps the backend with the existing `TOOL_CALL` and `TOOL_RESULT`
policy handler. Request policies can allow, deny, transform arguments or ask for
approval. Approval uses the existing `requestState` / `inputResponses` round trip;
the reviewed arguments and call identity stay on the server. Result policies can
allow, transform or suppress output. A result-phase ASK withholds the output;
interactive result review is not implemented. Adding it requires a server-held
pending result and an approval continuation that releases or discards that result
without executing the upstream tool again. Pending results need bounded retention,
identity binding and cancellation cleanup. An in-memory implementation can expire
reviews on restart; restart recovery and multiple workers require protected shared
storage. See the [result-review design](MCP_REGISTRY_GATEWAY.md#adding-interactive-result-review)
for the continuation flow and required tests. Result filtering cannot undo a side
effect already performed upstream.

The existing `/v1/sessions/{session}/mcp` route remains for built-in tools, custom
HTTP/stdio declarations and older runners. Its registry compatibility path uses
the same execution backend and policy handler. New runners use the general route
for registry tools and request only non-registry tools from the legacy route.
Legacy `tools/list` preserves runner errors instead of returning an incomplete
tool list as success. Per-service discovery at `/v1/mcp/{service}` works
independently of runner availability.
No downstream deployment must migrate its existing custom MCP route to opt out.

Unknown/unselected/disallowed services produce HTTP 403/404, and authentication
or missing context produces HTTP 401/422. Invalid RPC arguments return `-32602`.
Policy denials and upstream failures normally return HTTP 200 with a JSON-RPC
`error` (`-32000`). Disconnected services surface discovery failures to the runner.
Tool calls are not retried after transport failures: completion may be unknown.
Approval continuation happens before execution and is distinct from replaying a
failed upstream call. See the architecture doc for credential-safe diagnostics.

## Bring your own registry or gateway

| Integration | Supported today | Work still needed |
| --- | --- | --- |
| External Streamable HTTP MCP gateway | Configure its URL as an approved `McpService` with a supported auth mode and tool allowlist. | Agree which token the gateway accepts and which downstream services it owns. |
| External registry | Operator exports approved entries to registry YAML, or embedding code constructs `McpRegistryConfig` at startup. | Automated import, ID mapping, synchronization and revocation are not built in. File changes require restart. |
| Existing hosted catalog and gateway | Keep the deployment's existing UI, selection metadata and routing. OSS registry support is opt-in. | Validate downstream patch/build compatibility. Existing connection labels are not automatically OSS IDs. |
| Proprietary gateway | Inject `McpGatewayBackend`; the Omnigent policy adapter stays in front. | Implement and test the partner-specific client and identity contract. |
| Delegated enterprise identity | Existing provider resolvers remain available. | Audience-specific/on-behalf-of token exchange is not implemented. |

```mermaid
flowchart LR
  H[Local / remote / sandbox harness]
  subgraph server[Omnigent server]
    R[Approved registry snapshot]
    G[Omnigent MCP policy adapter]
    C[Credential for the external gateway]
    R --> G
    B --> C
  end
  ER[External registry] -.->|Operator export / custom import| R
  H -->|Session-authenticated MCP| G
  G <-->|Approved calls and returned results| B[McpGatewayBackend]
  B -->|Streamable HTTP and gateway credential| X[Enterprise MCP gateway]
  X --> M1[Upstream MCP A]
  X --> M2[Upstream MCP B]
```

The external gateway URL represents a normal approved upstream to Omnigent. That gateway
owns its downstream routing and credentials. Session context terminates at the
Omnigent adapter; the external gateway does not have to understand Omnigent
sessions. Omnigent still applies its session policies. A login token is not forwarded automatically, and `resource` configuration
does not implement an on-behalf-of exchange.

### Existing Python integration points

| Interface / class | Role and status |
| --- | --- |
| [`McpService`, `OAuthConfig`, `McpRegistryConfig`](../omnigent/server/mcp_registry.py) | Validated configuration models, suitable for constructing an approved snapshot. |
| [`McpRegistry(config, store)`](../omnigent/server/mcp_registry.py) | Concrete approved catalog and credential resolver, injected with `create_app(mcp_registry=...)`. No live catalog provider protocol yet. |
| [`McpGatewayBackend`, `RegistryMcpBackend`](../omnigent/server/mcp_gateway.py) | Importable execution protocol and default HTTP backend; inject with `create_app(mcp_gateway_backend=...)`. |
| [`McpPolicyAdapter`](../omnigent/server/mcp_policy_adapter.py) | Resolves trusted session context and applies existing policies around either backend. |
| [`ConnectionHooks`, `create_connection_router`](../omnigent/server/routes/connections_base.py) | Existing provider protocol and shared OAuth route factory. `McpOAuthHooks` implements the MCP flow. |
| [`AuthProvider`](../omnigent/server/auth.py) | Existing identity abstraction; inject with `create_app(auth_provider=...)`. |
| [`SessionMcpSelection`, `RegistryMcpSelection`](../omnigent/server/session_mcp_selection.py) | How scheduled-task fires and workers record their MCP services; a sandbox provider sets its own as `ManagedSandboxConfig.mcp_selection`. |
| [`CredentialStore`](../omnigent/stores/credential_store/sqlalchemy_store.py) | Existing encrypted grant persistence. The resolver owns refresh/exchange, the store owns persistence. |

### Execution extension point

The following protocol is implemented, with MCP SDK result types:

```python
class McpGatewayBackend(Protocol):
    async def list_tools(self, service: McpService, user_id: str) -> list[Tool]: ...

    async def call_tool(
        self, service: McpService, user_id: str, tool: str, arguments: dict[str, Any]
    ) -> CallToolResult: ...
```

Supply an instance with `create_app(..., mcp_registry=catalog,
mcp_gateway_backend=partner_backend)`. A backend receives a server-approved
service, trusted user ID and policy-transformed arguments; it receives no
`Conversation`, session headers or browser credential. Workspace context remains
the existing request-scoped workspace. Backend code owns its upstream authentication
and should raise credential-safe `ConnectionError` or `McpUpstreamError` failures;
unexpected failures are sanitized by the adapter. Cancellation should propagate,
and implementations must not silently replay non-idempotent calls.

The default backend resolves credentials and refresh through `McpRegistry`.
A standard external HTTP MCP gateway needs only registry configuration; a
proprietary client can implement this protocol. The catalog and Settings connection
flows remain registry-owned: backend injection alone does not replace account UI
or add a live external registry. This is a prototype extension point for partner
feedback, not a versioned stable SDK.

For a future live registry, the proposed boundary remains a **catalog provider**
(`list_services`, `get_service` for a trusted user/workspace). That interface is
not implemented. Session authorization and policy checks stay in Omnigent.

Useful feedback: who owns service IDs and entitlements, how revocations propagate,
which issuer/audience/scopes the gateway accepts, whether calls need end-user
delegation, and whether the external gateway speaks standard Streamable HTTP.
Those answers determine whether configuration is sufficient or a small adapter
is justified.
