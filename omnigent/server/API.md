# Omnigent Server API

Four namespaces: agent management (`/api/agents`), conversations
(`/v1/conversations`), sessions (`/v1/sessions`), and session
resources (`/v1/sessions/{session_id}/resources`).

## Compatibility Reference

| Namespace | Compatible with | Reference implementation |
|---|---|---|
| Agent Management (`/api/agents`) | Omnigent (ours) | No external reference — this is our own API. |
| Conversations (`/v1/conversations`) | Omnigent (ours) | No external reference. |
| Sessions (`/v1/sessions`) | Omnigent (ours) | No external reference. Session-first API for long-running agent interactions. See "Sessions API" section below. |
| Session file resources (`/v1/sessions/{session_id}/resources/files`) | Omnigent (ours) | No external reference. Files are scoped to their owning session. |

---

## Agent Management

### Create Agent

```
POST /api/agents
Content-Type: multipart/form-data

Parts:
  bundle: <tarball>       required — must contain config.yaml with a unique
                          name and optional description. The name becomes
                          the "model" for inference requests.

The server validates the bundle on upload: extracts it to a temporary
directory, parses config.yaml, and runs the spec validator. Name and
description are derived from the spec — no separate form fields.

201 Created
{
  "id": "ag_abc123",
  "object": "agent",
  "name": "my-agent",
  "description": "...",
  "created_at": 1774118382
}

409 Conflict — name already exists
400 Bad Request — invalid bundle (corrupt tarball, missing config.yaml,
    spec validation failure, missing name, path traversal, etc.)
```

### List Agents

```
GET /api/agents

Query parameters:
  limit (integer, optional, default: 20, max: 1000)
    Number of agents to return.

  after (string, optional)
    Cursor for forward pagination. Pass the `last_id` from a previous response
    to get the next page.

  before (string, optional)
    Cursor for backward pagination. Pass the `first_id` from a previous response
    to get the previous page.

  order (string, optional, default: "desc")
    Sort order by `created_at`. Either "asc" or "desc".

200 OK
{
  "object": "list",
  "data": [
    {"id": "ag_abc123", "object": "agent", "name": "my-agent", ...},
    {"id": "ag_def456", "object": "agent", "name": "other-agent", ...}
  ],
  "first_id": "ag_abc123",
  "last_id": "ag_def456",
  "has_more": false
}
```

Items in `data` have the same shape as the create/get response.

### Get Agent

```
GET /api/agents/{id}

200 OK — same shape as create response
404 Not Found
```

### Delete Agent

```
DELETE /api/agents/{id}

200 OK
{"id": "ag_abc123", "object": "agent.deleted", "deleted": true}

404 Not Found
```

Cancels all in-flight responses for this agent before deleting.

---

## Session File Resources

Upload files that can be referenced by `file_id` in `input_image` and `input_file`
content types. Files are immutable once uploaded and are scoped to their owning
session. The legacy global `/v1/files` endpoints are removed; clients must use
the session resource namespace.

### Upload File

```
POST /v1/sessions/{session_id}/resources/files
Content-Type: multipart/form-data

Parts:
  file: <binary>        required

201 Created
{
  "id": "file_abc123",
  "object": "session.resource",
  "type": "file",
  "session_id": "conv_abc123",
  "name": "report.pdf",
  "metadata": {
    "filename": "report.pdf",
    "bytes": 214961,
    "created_at": 1774118382
  }
}

400 Bad Request — missing file
404 Not Found — session not found
```

### List Files

```
GET /v1/sessions/{session_id}/resources/files

Query parameters:
  limit (integer, optional, default: 20, max: 1000)
  after (string, optional)
  before (string, optional)
  order (string, optional, default: "desc")
    Sort order by `created_at`. Either "asc" or "desc".

200 OK
{
  "object": "list",
  "data": [
    {"id": "file_abc123", "object": "session.resource", "type": "file", ...},
    {"id": "file_def456", "object": "session.resource", "type": "file", ...}
  ],
  "first_id": "file_abc123",
  "last_id": "file_def456",
  "has_more": false
}
```

### Get File

```
GET /v1/sessions/{session_id}/resources/files/{id}

200 OK — same shape as upload response
404 Not Found — session or file not found, including files owned by another session
```

### Delete File

```
DELETE /v1/sessions/{session_id}/resources/files/{id}

200 OK
{"id": "file_abc123", "object": "session.resource.deleted", "deleted": true}

404 Not Found
```

### Get File Content

```
GET /v1/sessions/{session_id}/resources/files/{id}/content

200 OK
Content-Type: <original media type>
<binary content>

404 Not Found
```

---

## Conversations

Conversations are created automatically. When a response has no `previous_response_id`,
the server creates a new conversation and assigns the response to it. When a response
has a `previous_response_id` pointing to the **latest** response in a conversation,
it joins that conversation.

When `previous_response_id` points to a **non-latest** response (a fork), the server
creates a new conversation. Items up to and including the fork point are copied into
the new conversation with new response IDs, and the new response is added there.
The original conversation is unchanged. Each conversation is always a linear thread
— no branching. Response IDs are globally unique, so `previous_response_id` is
never ambiguous across conversations.

Clients may optionally pass a conversation ID when creating responses (must be
paired with `previous_response_id`). Conversation APIs are primarily for
**retrieval** — listing past conversations, loading message history, and finding
the latest response ID to continue from.

### List Conversations

```
GET /v1/conversations

Query parameters:
  limit (integer, optional, default: 20, max: 1000)
    Number of conversations to return.

  after (string, optional)
    Cursor for forward pagination. Pass the `last_id` from a previous response.

  before (string, optional)
    Cursor for backward pagination. Pass the `first_id` from a previous response.

  order (string, optional, default: "desc")
    Sort order. Either "asc" or "desc".

  sort_by (string, optional, default: "created_at")
    Column to sort on. Either "created_at" or "updated_at".

200 OK
{
  "object": "list",
  "data": [
    {"id": "conv_abc123", "object": "conversation", "title": null, "created_at": ..., "updated_at": ...},
    {"id": "conv_def456", "object": "conversation", "title": "Weather chat", "created_at": ..., "updated_at": ...}
  ],
  "first_id": "conv_abc123",
  "last_id": "conv_def456",
  "has_more": false
}
```

Results ordered by `sort_by` column descending (newest first) by default.

### Get Conversation

```
GET /v1/conversations/{id}

200 OK
{
  "id": "conv_abc123",
  "object": "conversation",
  "title": null,
  "created_at": 1774118382,
  "updated_at": 1774118400
}

404 Not Found
```

### List Conversation Items

```
GET /v1/conversations/{id}/items

Query parameters:
  limit (integer, optional, default: 20, max: 1000)
  after (string, optional)
  before (string, optional)
  order (string, optional, default: "asc")
    Sort order by position in conversation. Either "asc" (chronological) or "desc".

200 OK
{
  "object": "list",
  "data": [
    {"id": "msg_aaa", "response_id": "resp_001", "type": "message",
     "role": "user", "status": "completed", "created_at": 1774118382,
     "content": [{"type": "input_text", "text": "What's the weather?"}]},
    {"id": "msg_bbb", "response_id": "resp_001", "model": "my-agent", "type": "message",
     "role": "assistant", "status": "completed", "created_at": 1774118384,
     "content": [{"type": "output_text", "text": "It's sunny in SF.", "annotations": []}]},
    {"id": "msg_ccc", "response_id": "resp_002", "type": "message",
     "role": "user", "status": "completed", "created_at": 1774118401,
     "content": [{"type": "input_text", "text": "And tomorrow?"}]},
    {"id": "fc_ddd", "response_id": "resp_002", "model": "my-agent", "type": "function_call",
     "status": "completed", "created_at": 1774118403, "name": "get_weather",
     "arguments": "{\"location\": \"SF\", \"date\": \"tomorrow\"}", "call_id": "call_001"},
    {"id": "fco_eee", "response_id": "resp_002", "type": "function_call_output",
     "status": "completed", "created_at": 1774118404,
     "call_id": "call_001", "output": "{\"forecast\": \"rain\", \"high\": 58}"},
    {"id": "msg_fff", "response_id": "resp_002", "model": "my-agent", "type": "message",
     "role": "assistant", "status": "completed", "created_at": 1774118406,
     "content": [{"type": "output_text", "text": "Rain expected, high of 58°F.", "annotations": []}]}
  ],
  "first_id": "msg_aaa",
  "last_id": "msg_fff",
  "has_more": false
}

404 Not Found — conversation doesn't exist
```

Items include all input and output messages, function calls, and function call
outputs accumulated across all responses in this conversation. Each item carries
a `response_id` linking it to the response that produced it. Model-produced items
(assistant messages, function calls, reasoning) include a `model` field identifying
the agent. User messages and function call outputs do not have `model` — the agent
is always recoverable from `response_id` if needed. To continue a conversation,
pass the `response_id` from the last item as `previous_response_id`.

### Update Conversation

```
PATCH /v1/conversations/{id}
Content-Type: application/json

{"title": "Weather chat"}

200 OK
{
  "id": "conv_abc123",
  "object": "conversation",
  "title": "Weather chat",
  "created_at": 1774118382,
  "updated_at": 1774118400
}

404 Not Found
400 Bad Request — invalid field
```

Currently only `title` (string | null) is updatable.

### Delete Conversation

```
DELETE /v1/conversations/{id}

200 OK
{"id": "conv_abc123", "object": "conversation.deleted", "deleted": true}

404 Not Found
```

Deletes the conversation and all associated tasks. Cancels any
in-flight tasks in the conversation before deleting.

---

## Sessions API (`/v1/sessions`)

A session-first API for long-running agent interactions. The session
is the primary resource. Tasks (responses) are internal
implementation details.

A session is a thin layer on top of a conversation: same backing
store, same items, same live SSE publisher. The session API exposes
four endpoints (create, get, post-event, stream) and a small set of
session-scoped events on the wire (see "Stream Events" below).

### Compatibility Reference

| Namespace | Compatible with | Notes |
|---|---|---|
| Sessions (`/v1/sessions`) | Omnigent (ours) | No external reference. Purpose-built for agent-native workflows: live tail, queued input, interrupt. |

### Session Lifecycle States

A session is always in one of these states:

```
idle -> running -> idle
                -> waiting -> running -> idle
                -> failed
```

- **idle**: No agent loop running. The session is ready to accept
  new events. This is the initial state when no `initial_items` are
  posted on creation, and the terminal state after a turn finishes.
- **running**: An agent loop is actively processing. The session's
  SSE stream is emitting events. New events can still be posted —
  they queue behind the current turn and are consumed at the next
  iteration checkpoint.
- **waiting**: The agent loop has parked the current turn waiting
  for an external signal (background tools, sub-agent completion,
  client tool result). Surfaced as a `session.status` event with
  `status: "waiting"`. The loop resumes (back to `running`) when
  the signal arrives. A claude-native session also reports `waiting`
  when its turn has ended but a background agent it started is still
  running. That edge names the agents in `background_agents`, and the
  session takes a new message right away.
- **failed**: An unrecoverable error occurred during processing.
  The session cannot accept new events.

`action_required` is intentionally NOT a session status — it lives at
the task layer (see runtime). The session schema's `status` field is a
`Literal["idle", "running", "waiting", "failed"]` and the route layer
rejects any other value with a 500 (fail loud).

### Session Object

The `SessionResponse` Pydantic model (defined in `server/schemas.py`)
is returned by JSON `POST /v1/sessions`, `GET /v1/sessions/{id}`, and
`PATCH /v1/sessions/{id}`:

```json
{
  "id": "conv_abc123",
  "agent_id": "ag_abc123",
  "status": "running",
  "created_at": 1234567890,
  "runner_id": "runner_abc123",
  "items": [
    {"id": "msg_aaa", "type": "message", "role": "user", "status": "completed",
     "content": [{"type": "input_text", "text": "Plan my trip"}]}
  ]
}
```

Fields:

  id (string, required)
    Unique session identifier; also the underlying conversation ID.
    Prefixed with `conv_`.

  agent_id (string, required)
    Durable identifier of the bound agent (e.g. `"ag_abc123"`). Stable
    across renames of the agent. The session is bound by ID, not name -
    name lookups are not supported.

  agent_name (string, optional)
    Human-readable display name of the bound agent (e.g.
    `"claude-native-ui"`). `null` when the server cannot
    resolve the agent row.

  status (string, required)
    Current lifecycle state: `"idle"`, `"running"`, `"waiting"`, or
    `"failed"`. A live `waiting` reads `"running"` here, which headless
    clients treat as unfinished.

  background_agents (array, optional)
    Background agents a claude-native turn left running after it ended,
    while the session waits on them. `status` still reads `"running"`
    then, so older clients keep waiting; clients that know this field
    show the session as waiting, with its composer free. Each entry has
    the same shape as a `background_tasks` entry. Omitted otherwise.

  created_at (integer, required)
    Unix timestamp (seconds) when the session was created.

  runner_id (string or null)
    Mutable runner binding for this session. `null` until the client
    binds a registered runner with `PATCH /v1/sessions/{id}`.

  external_session_id (string or null)
    Runtime-native session id this conversation wraps (e.g. Claude
    Code's session uuid for `omnigent claude` sessions). Populated
    by the wrapper bridge from the underlying runtime. `null` for
    regular AP-only conversations. Generic across runtimes — at most
    one external session per conversation.

  model_override (string or null)
    Per-session LLM model override, e.g. `"claude-opus-4-7"`. `null`
    means no override is active and the bound agent's spec model
    applies. Persisted on `conversations.model_override`; set via
    `PATCH /v1/sessions/{id}` (also the path the REPL's `/model`
    command uses) so the web picker and the TUI stay in sync.

  cost_control_mode_override (string or null)
    Per-session cost-control switch: `"on"` activates the spec's
    configured cost-control mode, `"off"` disables cost control for
    this session, `null` defers to the spec default. Persisted on
    `conversations.cost_control_mode_override`; set at create or via
    `PATCH /v1/sessions/{id}` (the web "Cost Optimized" toggle) and
    read by the cost-control advisor pipeline at turn start.

  git_branch (string or null)
    Git branch checked out in the session's worktree, e.g.
    `"feature/login"`. Set only when the session was created with a
    server-created git worktree (the `git` block of create); `null`
    otherwise. A non-null value drives the "delete local branch"
    cleanup option on session delete. See
    `designs/SESSION_GIT_WORKTREE.md`.

  items (array, default `[]`)
    Committed conversation items in chronological order: user
    messages, assistant messages, function calls, function-call
    outputs, reasoning. Each item shape matches the
    `GET /v1/conversations/{id}/items` schema.

  pending_elicitations (array, default `[]`)
    Outstanding `response.elicitation_request` event payloads at
    snapshot build time. Replayed by the client as ApprovalCard blocks
    on cold load, since the live SSE stream has no replay buffer.

  open_surfaces (array or null, default `null`)
    The session's live A2UI surface instances, each `{instance_id,
    surface_id, anchor_item_id, revision, title, producer {kind, name},
    interactive, waiter_open, action_cursor, consumed_component_ids}`.
    An `a2ui_surface_mutation` instance missing here renders read-only.
    Empty while the `a2ui` feature is off; `null` when the server didn't or
    couldn't read them, in which case a client keeps the live surfaces it
    has. Only the session snapshot reads them.

  pending_inputs (array, default `[]`)
    Un-consumed web-composer user messages on native-terminal
    (claude-native / codex-native) sessions at snapshot build time,
    each `{pending_id, content}`. Native sessions don't persist a web
    message at POST time (the transcript forwarder is the single
    writer), so the Omnigent server holds these in-memory and replays them
    here — the client re-hydrates the optimistic "queued message"
    bubble so it survives navigation / an SSE rebind. Drained when the
    message round-trips back (the matching `session.input.consumed`
    carries `cleared_pending_id`). Messages still queued when an
    `interrupt` cancelled the turn are left out, so a reload does not
    redraw a bubble the person stopped. Empty for non-native sessions,
    which already carry the message in `items`.

  failed_inputs (array, default `[]`)
    Saved startup inputs (see `initial_input` below) that were never
    delivered, e.g. because the managed sandbox host did not come online.
    Same `{pending_id, content, created_by?}` shape as `pending_inputs`, in
    submission order. File blocks keep their `file_id`, so attachments stay
    downloadable from this session. Each also carries `preceding_item_ids`
    and `following_item_ids`: up to 20 ids each of the transcript items
    saved just before it (newest first) and just after it (oldest first).
    Clients show these as undelivered messages next to the nearest of those
    items they render; a `retry_session` that redelivers them removes them.

  todos (array, default `[]`)
    Current native Plan/TODO list reported by a harness.
    Each item: `{content: string, status: "pending"|"in_progress"|"completed",
    activeForm: string}` where `activeForm` is the gerund form of the
    current activity (e.g. `"Running tests"`). Stored under a reserved
    key in the existing compressed session-state metadata and updated by
    `external_session_todos` events. Empty before the first Plan update.

  terminal_pending (boolean, default `false`)
    `true` while the runner is auto-creating the terminal for a
    terminal-first session (claude-native / codex-native), so the Web UI
    shows a spinner on the Terminal pill instead of a silent greyed-out
    button. Cleared to `false` once the terminal lands or auto-create
    fails; from then on the client relies purely on whether a terminal
    resource exists. Set by two paths: (1) directly by the Omnigent server at
    session creation for host-launched terminal-first sessions, so the
    spinner appears immediately before the runner even starts; (2) by the
    relay when the runner's `session.terminal_pending` events arrive,
    covering non-host-launched sessions. The in-memory cache is read at
    snapshot time so a client connecting mid-spin-up still sees the spinner.

### Create Session

Two request shapes are accepted.

#### Create From Uploaded Agent Bundle

```
POST /v1/sessions
Content-Type: multipart/form-data

metadata: JSON string part, e.g. {"title": "debug auth flow"}
bundle: agent .tar.gz file part
```

Request parts:

  metadata (JSON string, required)
    Session metadata. Shape matches `SessionCreateMetadata`:
    `{title?: string | null, labels?: object, reasoning_effort?: "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | null, model_override?: string | null, workspace?: string | null, terminal_launch_args?: string[] | null}`.
    `model_override` and `reasoning_effort` are session-level and win over
    the uploaded bundle's `executor.model` / `executor.reasoning_effort`, as on
    the JSON create. Servers that accept `model_override` here report
    `session_bundle_model_override` in `GET /v1/info`; older ones reject it.
    `terminal_launch_args` carries pass-through CLI args for a native
    terminal wrapper, e.g. `["--permission-mode", "bypassPermissions"]`
    (same field as the JSON create path below). Unknown fields fail with 400.

  bundle (file, required)
    Agent tarball. The server validates it exactly like
    `POST /api/agents`: extract the bundle, load `config.yaml`, and
    require a spec `name`.

201 Created:

```json
{"session_id": "conv_abc123"}
```

The server stores the bundle, then creates the `conversations` row
and the session-scoped `agents` row in one database transaction. The
new agent row has `agents.kind` set to `'session'`,
and `conversations.agent_id` points at that agent. If the database
agent write fails, the conversation row rolls back. If multipart or
bundle parsing fails, no database row is written.

400 Bad Request - invalid metadata or invalid agent bundle
409 Conflict - agent write violates a uniqueness constraint
422 Unprocessable Entity - required multipart part is missing

#### Create From Existing Agent

```
POST /v1/sessions
Content-Type: application/json

{
  "agent_id": "ag_abc123",
  "initial_items": [],
  "title": "debug auth flow",
  "labels": {"env": "test"},
  "host_id": "host_abc123",
  "workspace": "/Users/alice/myrepo",
  "git": {"branch_name": "feature/login", "base_branch": "main"},
  "terminal_launch_args": ["--permission-mode", "bypassPermissions"]
}
```

This preserves the existing sessions API contract for clients that
already uploaded or registered an agent. The response is the full
`SessionResponse` shape with `id` set to the new conversation id.

  initial_input (object or null)
    When `/v1/info` advertises `durable_initial_input: true`, managed creates
    can include one user `message` or SDK skill `slash_command` event. For example:
    `{"type":"message","data":{"role":"user","content":[{"type":"input_text","text":"Run the tests"}]}}`.
    The server saves the input before accepting the create (a create whose input
    can't be saved is refused and leaves no session), then dispatches it
    through the normal event handler on the replica holding the new host.
    Closing the creating browser after acceptance does not cancel delivery.
    Do not also POST that input to `/events`. `initial_items` keeps its existing
    history-seeding behavior and cannot be combined with `initial_input`.
    Attribution comes from the authenticated creator; EDIT permission and input
    policies are checked again at dispatch. Pending input appears in the session
    snapshot's `pending_inputs`. Additional messages sent to `/events` during
    startup are also saved and acknowledged immediately, in submission order,
    unless the launch already failed or the bound host is gone; those take the
    ordinary error or relaunch path.
    Up to 100 pending inputs are accepted per session; excess sends are refused.

    Pending messages use the existing conversation items and status fields.
    SDK dispatch activates them into ordinary history; native transcript echoes
    replace their pending rows. The normal SDK history recovery is unchanged.
    A failure before submission retains the saved input for `retry_session`.
    After native submission, recovery restores receipt matching without resending
    the prompt: a missing acknowledgement cannot prove it was not executed.
    `interrupt` and `stop_session` cancel inputs that have not been submitted,
    keeping them out of runner recovery history and forks.

    To include files, send `multipart/form-data` with the same JSON request in a
    `metadata` part and repeated `initial_files` file parts. Upload validation,
    quotas and session file ownership match the ordinary file upload endpoint.
    Bundled managed creates can also include `initial_input` in their metadata
    and `initial_files` alongside the agent bundle.

  host_type (string, "external" | "managed", default "external")
    How the session's host is obtained. `"external"` (the default,
    and the pre-existing behavior): the session runs on
    caller-managed compute — a host registered via `omnigent host`
    (pass `host_id`) or a caller-managed runner (no `host_id`).
    `"managed"`: the SERVER provisions a sandbox host from its
    `sandbox:` config (see `omnigent/server/managed_hosts.py`),
    starts `omnigent host` inside it, binds the session to it, and
    launches the runner there. With `"managed"`, `workspace` must
    NOT be set (422) — the server chooses it — and `host_id`, when
    set, names the NEW sandbox host rather than an existing one: 32
    lowercase hex characters, sent only when `GET /v1/info` reports
    `request_managed_sandbox_host_id`, so the caller can route the
    session's requests by it before the host connects. It is recorded
    in the `omnigent.sandbox.requested_host_id` label until the host
    binds; null lets the server mint one, which a host-sharded server
    also records there when the create carries a slice key. A
    malformed id, or one on a child (`parent_session_id`) create, is
    a 422; an id that names an
    existing host, or whose `managed-<first 8 hex>` name one of the
    caller's hosts already uses, is a 409 `already_exists`, raised
    before the session is created. The multipart bundle create takes
    it in `metadata` the same way.
    Provisioning runs in the BACKGROUND: the create returns
    immediately with `host_id` / `workspace` null, and they appear
    on `GET /v1/sessions/{id}` once the sandbox host registers. A
    message POSTed before the launch settles waits for it (and
    reports a settled launch failure as 409 `managed_launch_failed`,
    including its recorded cause) instead of
    failing with "no runner bound". A message that waits out a launch
    still running (at create, or when a stopped sandbox is woken) gets
    503 `sandbox_starting` if it sent
    `x-omnigent-hold-when-host-offline: on`, otherwise 503
    `runner_unavailable`. Neither case records the message, so it can
    be sent again. 400 when the server has no
    `sandbox:` config or the configured provider lacks managed
    support. Deleting a managed session terminates its sandbox
    (best-effort), including a session deleted mid-provision.

  host_id (string or null)
    Host to launch the runner on. When set, `workspace` is required
    and validated against the agent's `os_env.cwd` boundary on that
    host (see `designs/SESSION_WORKSPACE_SELECTION.md`).

  workspace (string or null)
    Absolute path on the host. Required when `host_id` is set. When
    `git` is also set, this is the source repository directory; the
    created worktree becomes the stored workspace.

  git (object or null)
    Optional git worktree options. When present (requires `host_id`),
    the server creates a worktree for a new branch on the host and
    starts the runner in it. Shape: `{branch_name: string,
    base_branch?: string | null}`. `branch_name` is validated against
    git ref-format rules. See `designs/SESSION_GIT_WORKTREE.md`.

  terminal_launch_args (array of strings or null)
    Optional pass-through CLI args for a native terminal wrapper
    (claude / codex), e.g. `["--permission-mode", "bypassPermissions"]`
    (the web UI's permission-mode selector). Set at create time so the
    runner has them on the session row before it auto-launches the
    terminal. The flat-list shape is the security
    boundary — no key for a caller to smuggle launch wiring (bridge
    dir, Omnigent URL, auth), which stay runner-owned. Bounds (count /
    length) are validated server-side; a malformed list returns 400.
    `null` for non-native sessions. Settable later via
    `PATCH /v1/sessions/{id}` (last-write-wins). See
    `designs/NATIVE_RUNNER_SERVER_LAUNCH.md`.

400 Bad Request - invalid terminal_launch_args (count / length bounds)
404 Not Found - no agent with that id
409 Conflict - a managed create's host_id names an existing host, or
  its `managed-<first 8 hex>` name is already taken
422 Unprocessable Entity - invalid request body

### List Sessions

```
GET /v1/sessions

200 OK — paginated list whose `data` entries match `SessionResponse`
minus `items` and snapshot-only fields.
```

Supports cursor pagination and filters such as `search_query` and
`include_archived`.

Clients should always send `visibility` explicitly: `mine` lists owned
active sessions, `shared` lists accessible active sessions owned by someone
else, `archived` lists accessible archived sessions, and `all` lists all
accessible active sessions. `include_archived=true` also includes archived
sessions with `visibility=all`; the other modes determine archive filtering
themselves. The server still defaults to `all` for older clients. Without
authentication, `mine` and `shared` behave like `all`.

The `kind` filter scopes which conversation kinds are listed:
`default` (the default) returns only top-level user-initiated
sessions, `sub_agent` returns only sub-agent child sessions, and
`any` returns both. `any` powers the new-session agent picker's
discovery of agents that are only bound to sub-agent sessions.

When liveness is wired, each list item includes two orthogonal signals
(matching `GET /health` for the same session id and the
`WS /v1/sessions/updates` list item fields):

  runner_online (boolean)
    Strict runner liveness — `true` iff a runner tunnel is currently
    registered. The sole reachability signal (a dead runner on a live
    host reads `false` here, not `true`).

  host_online (boolean | null)
    Whether the session's host tunnel is live (status online and fresh
    within the host liveness TTL). `null` when the session has no host
    binding. Used to distinguish "runner asleep, host alive — send a
    message to relaunch" from "host offline — reconnect/fork"; never
    folded into reachability.

### Get Session (Snapshot)

```
GET /v1/sessions/{session_id}[?include_items=true&include_liveness=true&include_usage=true&include_live_status=true&refresh_state=false]

200 OK — body matches the `SessionResponse` shape above.
404 Not Found — no session with that id
```

Returns the current snapshot: identity, lifecycle status, all
committed items, and any queued (unconsumed) inputs. Combined with the
live stream, this is the reconnect contract — see "Reconnect
Contract" below.

  include_items (query param, boolean, default `true`)
    When `false`, the committed-items read is skipped and `items` is
    `[]` (an empty list, not an absent field). For callers that
    hydrate the transcript through the paginated
    `GET /sessions/{id}/items` endpoint (the web chat surface), the
    snapshot's copy is redundant and the items read is the most
    expensive step of the snapshot build.

  include_liveness (query param, boolean, default `true`)
    When `false`, the runner/host liveness lookup is skipped and
    `runner_online`/`host_online` stay unset. For callers that source
    liveness from the `/health` poll and the live stream (the web
    chat surface), the snapshot's copy is redundant.

  include_usage (query param, boolean, default `true`)
    When `false`, skip the session/sub-agent usage tree read. The response
    sets `usage_included=false`, `total_cost_usd=null`, and
    `usage_by_model=null`: usage is unknown, not zero or the parent's own
    spend. Runner metadata reads use this option. The web chat also opts
    out and loads display usage separately, so a slow usage store does not
    block opening the session. Budget enforcement is unchanged.

  include_live_status (query param, boolean, default `true`)
    When `false`, skip the live-status probe of the session's bound runner
    on a status-cache miss and report `status` from the cached or persisted
    value. Runner metadata reads use this option: the probe would target the
    very runner waiting on the response.

  refresh_state (query param, boolean, default `false`)
    When `true`, runner-derived snapshot overlays (for example skills
    and Codex-native model options) are refreshed from the bound runner
    instead of served from AP-process memory. Browser reload/bind
    requests use this so a page refresh pierces stale capability
    caches after a server-side bug fix.

When runner liveness is wired (and not skipped via
`include_liveness=false`), the snapshot includes:

  runner_online (boolean)
    Whether the session's bound runner/host is reachable. This is
    session-scoped (authorized by access to the session), and matches
    `GET /health?session_id=...` for the same id.

#### Load Display Usage Separately

```
GET /v1/sessions/{session_id}?include_usage=true&include_items=false&include_liveness=false&refresh_state=false

200 OK — body matches `SessionResponse`, with `usage_included=true`.
404 Not Found — no session with that id is visible to the caller
```

After opting out of usage on the initial snapshot, display clients can make a
second GET on the same endpoint with the flags above. It returns the session's
complete subtree cost and per-model usage, including archived sub-agents,
without reloading transcript items or liveness. It still builds normal session
metadata: `refresh_state=false` avoids forced cache invalidation, but cache
misses can still require runner/model work. Unpriced cost and unrecorded model
usage remain `null`. The response is `Cache-Control: no-store`; read failures
return an error, never a zero total.

This request runs independently of initial snapshot and transcript loading.
Display clients consume only `total_cost_usd`, `cost_hidden` and `usage_by_model`
from its response, keep usage unknown until it arrives, and must not overwrite newer
streamed usage with an older in-flight response. Keep this fetch outside the
shared session-metadata query/cache so it cannot delay metadata reads or
replace newer metadata. The request performs its own authorization; the initial
snapshot does not start a detached usage worker.
Older servers omit `usage_included` and ignore `include_usage`; their snapshot
already includes usage, so clients should not issue the separate request.

### Delete Session

```
DELETE /v1/sessions/{session_id}[?delete_branch=true]

200 OK — {"id": "conv_abc123", "deleted": true}
409 Conflict — `delete_branch=true` but the host/runner is offline,
  so worktree cleanup cannot run. Delete without the flag, or wait
  for the runner to reconnect.
404 Not Found — no session with that id
403 Forbidden — caller is not the session owner
```

Requires owner-level access. Tears down runner-side resources, session
files, and the conversation row.

  delete_branch (query param, boolean, default `false`)
    Opt-in git cleanup. When `true` and the session has a
    server-created worktree (`git_branch` set), the host removes the
    worktree directory and deletes its branch (`git worktree remove
    --force` then `git branch -D`). Ignored for sessions with no
    worktree. If the host tunnel is down, the delete is rejected
    with 409 rather than a misleading 404; a host-reported git
    failure is still logged and does not block the delete. See
    `designs/SESSION_GIT_WORKTREE.md`.

### Bind Session Runner

```
PATCH /v1/sessions/{session_id}[?include_usage=true]
Content-Type: application/json

{
  "runner_id": "runner_abc123",
  "title": "debug auth flow",
  "labels": {"env": "test"},
  "reasoning_effort": "high",
  "model_override": "claude-opus-4-7",
  "collaboration_mode": "plan",
  "external_session_id": "a1b2c3d4-1234-5678-9abc-def012345678"
}
```

The optional `include_usage=false` query parameter skips usage aggregation in
the response, with the same unknown-usage contract as GET. It does not change
the update or its authorization. Native launch metadata writes use it to
avoid waiting for display costs after persisting a new native thread id.

Request body:

  runner_id (string, optional)
    Runner id that is already registered with the server's tunnel
    registry. Empty strings fail with 400.

  title (string or null, optional)
    Session title update. `null` leaves the title unchanged.

  labels (object, optional)
    Labels to merge into the existing session labels.

  reasoning_effort (string or null, optional)
    Per-session reasoning-effort hint. Accepted metadata values are
    `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`.
    Provider-specific support is validated when a turn executes.
    Clear values follow the existing sessions API semantics.

  model_override (string or null, optional)
    Per-session LLM model identifier the workflow should use on
    subsequent turns instead of the agent spec's `llm.model`,
    e.g. `"claude-opus-4-7"`. The server does not enumerate valid
    models — the executor validates at turn start. Clear aliases
    `"default"`, `"off"`, and `"reset"` remove the override
    (matching the REPL `/model` command); empty / whitespace-only
    strings fail with 400 rather than silently clearing.
    Leaves the column unchanged when omitted or `null`.

  collaboration_mode (string, optional)
    Codex-native collaboration-mode string. `"plan"` enters Plan mode;
    `"default"` returns to Default mode. Only valid for sessions whose
    wrapper label is `codex-native-ui`. Explicit toggles are forwarded
    to the live runner as `plan_mode_change` before the label is
    persisted; if no live runner or loaded Codex bridge can apply the
    change, the request fails and the stored mode is left unchanged.

  cost_control_mode_override (string or null, optional)
    Per-session cost-control switch: `"on"` activates the spec's
    configured cost-control mode, `"off"` disables cost control for
    this session. Explicit `null` clears the override back to the
    spec default; omitting the field leaves the stored value
    unchanged (`"off"` is a real value here, so field presence — not
    a clear alias — is the clear signal). Any other value fails with
    400 `invalid_input`.

  external_session_id (string, optional)
    Runtime-native session id this conversation wraps (e.g. Claude
    Code's session uuid). Idempotent on same-value writes; the server
    rejects attempts to overwrite an already-set different value with
    400 `invalid_input`. Wrapper bridges should write the value once
    when they first observe it from the underlying runtime.

200 OK - body matches the `SessionResponse` shape above, with
`runner_id` set to the newly bound value when `runner_id` was present.

400 Bad Request - runner is not currently registered; `collaboration_mode`
is used on a non-Codex-native session; or `external_session_id` would
overwrite a different existing value
404 Not Found - no session with that id
409 Conflict - `runner_id` was sent while a move onto a new sandbox holds
the session (see "Move Session to a New Sandbox"), or the session's
runner changed while the request was being handled

This is the mutable affinity primitive for Alpha. The same endpoint
serves create-bind, resume-bind, and recover-bind: the client starts a
runner, waits for registration, then PATCHes the session to the new
runner id. The write replaces any previous value in
`conversations.runner_id`; no history table is maintained.

### Codex-specific APIs

Codex-native session routes, including the Codex Goal subresource, are
documented in [codex-API.md](codex-API.md).

### Post Event

```
POST /v1/sessions/{session_id}/events
Content-Type: application/json

{
  "type": "message",
  "data": {
    "role": "user",
    "content": [{"type": "input_text", "text": "What about hotels?"}]
  }
}

The encoded request-body limit is 10 MiB. The request may also be a top-level
JSON array of 1-100 events:

[
  {"type": "external_conversation_item", "data": {"source_id": "record-1", ...}},
  {"type": "external_conversation_item", "data": {"source_id": "record-2", ...}}
]

Batch entries are processed in order and each entry uses the same
`SessionEventInput` contract described below. A batch response is a JSON array
of acknowledgements in the corresponding order. Batch processing is not
atomic: if a later event fails, earlier events may already have completed.
Retrying source-keyed `external_conversation_item` events is idempotent.

Request body matches `SessionEventInput`:

  type (string, required)
    Event/input discriminator. Recognized values:
      - "message"               — a user message
      - "function_call_output"  — a client-side tool result
      - "function_call"         — a queued tool call (rare; mostly
                                  emitted by the runtime, not clients)
      - "reasoning"             — a queued reasoning item
      - "tool_result"           — alias surfaced by some clients;
                                  see `ITEM_TYPE_TO_DATA_CLS` for the
                                  canonical set
      - "interrupt"             — preempt the running loop (see below)
      - "compact"               — explicit context compaction. Forwarded
                                  to the bound runner; for claude-native
                                  sessions the runner injects `/compact`
                                  into the terminal (Claude Code compacts
                                  its own context) and the Omnigent server
                                  skips its own compaction. For in-process
                                  harnesses the runner 204 no-ops and the
                                  Omnigent server runs the compaction itself
                                  (summarises history, persists a
                                  `compaction` item). Payload: `{}`.
      - "clear"                 — run the harness's own `/clear` in a
                                  native session's terminal. Forwarded to
                                  the bound runner, which types `/clear`
                                  for claude-native and codex-native
                                  sessions (and relaunches opencode-native
                                  in place); the harness then moves the
                                  terminal onto a fresh session that live
                                  viewers follow via `session.superseded`.
                                  For claude-sdk (servers reporting
                                  `session_claude_sdk_clear` in
                                  `/v1/info`), the server checks the
                                  caller owns the top-level session, asks
                                  the runner to drop its live SDK client
                                  with `continue_in_new_session: true`
                                  (an older runner's 204 is accepted), and
                                  continues the work in an empty session
                                  on the same host, workspace and runner,
                                  returning its id as `session_id`. A
                                  running or starting turn is a 400; a
                                  clear already moving the session is a
                                  409, as is a message sent meanwhile. A
                                  runner leaves an unmarked claude-sdk
                                  clear unsupported (204). Other harnesses
                                  get a 400. Payload: `{}`.
      - "stop_session"          — terminate the live session without
                                  deleting the conversation (owner-only;
                                  requires LEVEL_OWNER). Forwarded
                                  harness-agnostically to the bound
                                  runner, which hard-kills the external
                                  process for harnesses that have one
                                  (claude-native kills its tmux pane) and
                                  204s for in-process harnesses; for a
                                  host-launched session the host's runner
                                  subprocess is stopped too, so its tunnel
                                  drops and `runner_online` flips false.
                                  Stop is non-sticky: no persistent marker
                                  is written, so the next message
                                  auto-relaunches a runner on a live host
                                  (there is no separate "resume" event).
                                  The conversation transcript is
                                  preserved. Returns `{queued: false}`.
      - "external_conversation_item"
                                — internal terminal-observed item
                                  envelope; appends/broadcasts without
                                  starting a duplicate task. Requires
                                  LEVEL_OWNER or the session's bound
                                  runner credential, also in batches;
                                  editors and managers receive `403`.
                                  Integrations that posted as an editor
                                  must post as the owner or via the runner.
      - "external_output_text_delta"
                                — internal terminal-observed assistant
                                  text delta; publishes a transient
                                  `response.output_text.delta` SSE event
                                  without persisting an item or starting
                                  a task. Payload: `{delta: string}`.
                                  The final completed message still
                                  arrives through
                                  `external_conversation_item`.
      - "external_session_status"
                                — internal terminal-observed status edge;
                                  publishes a `session.status` event with
                                  data `{status: "running" | "waiting" |
                                  "idle" | "failed"}`
      - "external_background_work"
                                — internal runner report of work that
                                  outlives a turn; publishes no status edge.
                                  Payload: at least one of `{running: bool,
                                  background_task_count: int}`, with optional
                                  `background_tasks` detail for the count.
                                  `running` sets the session list's
                                  `background_work_running`. The count
                                  publishes a `session.background_tasks`
                                  event for the composer; `0` clears it. A
                                  runner the session is no longer bound to
                                  gets 403.
      - "subagent.status"        — internal transcript-inactivity observation.
                                  Payload: `{idle: true}`; only literal `true`
                                  is accepted. Uses the existing idle publisher
                                  (including persistence, response cleanup and
                                  parent UI updates), then returns without
                                  forwarding completion to the runner.
                                  Optional fields: `response_id`,
                                  `background_task_count`, `background_tasks`,
                                  `blocked_on`, as for external_session_status.
                                  Returns `{queued: false}`. Activity resumes
                                  through external_session_status running.
                                  On an older server's explicit unknown-event
                                  rejection (400, `invalid_input`), the native
                                  forwarder skips subsequent idle observations
                                  until restart. No fallback status is sent;
                                  transcript and ordinary status delivery
                                  continue. Other errors retain normal retries.
      - "external_session_usage"
                                — internal terminal-observed token-usage
                                  update; persists `context_tokens` /
                                  `context_window` on conversation labels
                                  and publishes a `session.usage` event.
                                  Payload: at least one of
                                  `{context_tokens: int, context_window: int}`
                                  (native harnesses may also send cumulative
                                  `cumulative_cost_usd` / `cumulative_input_tokens`
                                  / `cumulative_output_tokens` / `model`). The
                                  published `session.usage` event additionally
                                  carries `total_cost_usd` (cumulative session
                                  spend, USD) when the session is priced; it is
                                  omitted when unpriced. A context-only report
                                  publishes the event without cost fields. A
                                  cost report that lands while its spawn tree's
                                  roll-up runs, or within about a second (longer
                                  for large trees) after one, publishes only its
                                  context fields at once, or nothing if it has
                                  none; the tree's next roll-up publishes the
                                  cost, and a failed deferred roll-up is logged
                                  and dropped. Clients keep their cached cost
                                  while the fields are absent. The priced total is
                                  also seeded on the session snapshot as
                                  `total_cost_usd` (`null` when unpriced). With
                                  `OMNIGENT_HIDE_COST=1` both omit the cost and
                                  carry `cost_hidden: true`, so clients clear a
                                  cached cost.
      - "external_reasoning_effort_change"
                                — internal terminal-observed thinking-level
                                  update from a native forwarder. Persists
                                  `reasoning_effort` and publishes a
                                  `session.reasoning_effort` event. Payload:
                                  `{reasoning_effort: string | null}`; `null`
                                  clears to the model default.
      - "external_codex_collaboration_mode_change"
                                — internal Codex app-server collaboration-mode
                                  update. Persists the mode kind as label
                                  `omnigent.codex_native.collaboration_mode`.
                                  Payload: `{mode: "default" | "plan"}`.
      - "external_compaction_status"
                                — internal terminal-observed compaction
                                  edge from the claude-native forwarder
                                  (Claude Code's `PreCompact` and
                                  post-compaction `SessionStart
                                  source=compact` hooks). Republishes as
                                  `response.compaction.in_progress` /
                                  `.completed` / `.failed` so the web UI
                                  brackets Claude's own terminal
                                  compaction with its spinner. Payload:
                                  `{status: "in_progress" | "completed" |
                                  "failed"}`.
      - "external_session_todos"
                                — internal native Plan update from a harness.
                                  Stores the validated snapshot under a reserved
                                  key in existing compressed `session_state`
                                  metadata and publishes `session.todos`. Payload:
                                  `{todos: [{content: str, status:
                                  "pending"|"in_progress"|"completed",
                                  activeForm: string}]}`.
                                  Malformed items are dropped; item/text/byte
                                  bounds fail the request with 400.
    The route validates `type` against the conversation entity's item
    discriminator map plus the documented control/internal event types.
    Unknown values fail loud with 400 — they are NOT silently enqueued.

  data (object, required)
    Type-specific payload. For `"message"`, `{role, content: [...]}`.
    For `"interrupt"`, typically `{}`. The route also validates `data`
    against the item-type's Pydantic data class for non-interrupt
    types (400 on schema mismatch).

202 Accepted
{"queued": true}                            # regular queued item events
{"queued": false}                           # "interrupt" and status/control bypasses
{"queued": false, "item_id": "item_..."}    # "external_conversation_item"
{"queued": true, "pending_id": "pending_..."} # native-terminal "message" (see below)
{"queued": true, "rejected": true, "reason": "..."} # definitive native launch failure
[{"queued": false, "item_id": "item_..."}, ...] # top-level event array

400 Bad Request — unknown `type`, or `data` fails the per-type schema
404 Not Found — no session with that id
422 Unprocessable Entity — request body fails Pydantic validation
```

**Definitive native launch failures** retain HTTP 202 and return `rejected: true`
with a `reason`. The input was consumed as a failed turn; it is not queued for
later delivery. Clients can report the failure and cancel associated future work.

**Native-terminal `message` events return `pending_id`.** On
claude-native / codex-native sessions a web-composer `message` is NOT
persisted at POST time (the transcript forwarder is the single writer);
the server records it in an in-memory pending-inputs index and returns
its `pending_id`. The id is what makes the bubble durable across a
rebind: it (a) re-hydrates from the snapshot's `pending_inputs` (the
replayed bubble carries the id) and (b) is dropped by id when the
matching `session.input.consumed` arrives carrying `cleared_pending_id`.
A client *may* adopt the id onto its live optimistic bubble for id-based
dedupe; the first-party web client deliberately does NOT (it keeps a
client temp id for React-key stability and relies on a stable key +
FIFO matching), so adoption is optional, not required.

A failed transcript append restores pending inputs with their prior delivery
uncertainty, including entries that expired while persistence was in flight.
A later mirror cannot report a possibly recorded input as definitely undelivered.

**Interrupt is dual-path on purpose.** Posting `{"type": "interrupt"}`
is exposed as an event for API uniformity, but it does NOT enter the
queue — the route invokes the loop's `cancel_loop` directly so the
interrupt can preempt items already queued in front of it. On every
user-triggered cancel the server emits BOTH `response.incomplete`
(reason `"user_interrupt"`, from the runtime) AND
`session.interrupted` (from the route). Co-emitting the
Responses-style event lets off-the-shelf parsers close cleanly while
the session-scoped event carries the cancel intent for session-aware
clients. On native-terminal sessions an `interrupt` the runner accepted
also settles the web messages still queued at that moment: they leave
`pending_inputs`, and a later transcript mirror that jumps over one
drains it without persisting a `native_prompt_not_recorded` error (an
exact mirror of it still drains it normally, since the agent did record
it). A message sent after the Stop, or an interrupt the runner did not
accept, leaves the queue as it was. The internal terminal-observed
envelopes also bypass the queue: `external_conversation_item`
appends/broadcasts an already-observed item and returns its stored
`item_id`, while `external_output_text_delta` publishes a transient
`response.output_text.delta` event without persisting. Its `data` is
`{delta: string, message_id?: string, index?: integer, final?: boolean}`:
`delta` is required; the optional `message_id` / `index` / `final` are
set only for terminal-observed live streaming (claude-native), where
they let a client scope an in-flight buffer to one assistant message,
order its chunks, and detect the last one (the authoritative final text
still arrives separately via `external_conversation_item`). They are
omitted for ordinary task streaming, so the published event's wire shape
is unchanged when absent. `external_session_status` publishes a
`session.status` event without
creating a task or item. Runner-hosted native sub-agent sessions also
mirror that status into the parent stream as `session.child_session.updated`
when the child is registered for fan-out. New user-facing event types should
default to the queue.

### Resolve Elicitation (URL-based)

```
POST /v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve
Content-Type: application/json

{"action": "accept"}   # or "decline" / "cancel"; optional "content": {...}

202 Accepted
{"queued": false}

404 Not Found — no session with that id
422 Unprocessable Entity — body fails Pydantic validation (e.g. a bad
    `action` value)
```

Delivers a human approval verdict for an outstanding elicitation (one
published as a `response.elicitation_request` SSE event) to a dedicated,
owner-gated URL. The `elicitation_id` rides in the URL path; the body is
the MCP `ElicitationResult` — `action` plus optional form `content`.
Requires LEVEL_EDIT on the session.

This is the URL-based counterpart to posting an `approval` event to
`POST .../events`: both converge on the same server-side resolver (set
the parked Future, publish `response.elicitation_resolved` to clear the
pending-elicitation badge, and forward the verdict to the bound runner).
Routing the verdict through this resource-scoped URL keeps human
approval on a dedicated path rather than an in-band session event —
which is what policy ASK gates rely on, so the verdict cannot be
conflated with a generic session event. Any value other than
`action: "accept"` denies.

### A2UI Surfaces

```
POST /v1/sessions/{session_id}/a2ui/render
Content-Type: application/json

{"op_id": "call_abc", "messages": [...A2UI v1.0 messages...],
 "owner_invocation_id": null, "wait": false,
 "producer": {"kind": "tool", "name": "my-agent"}}

200 OK
{"surfaces": [{"surface_id": "booking", "instance_id": "9f1c…",
               "revision": 1, "item_id": "…"}],
 "waiter_id": null}

422 Unprocessable Entity
{"error": {"code": "VALIDATION_FAILED", "surface_id": "booking",
           "path": "/0/updateComponents/components/3", "message": "…"}}
```

```
POST /v1/sessions/{session_id}/a2ui/surfaces/close
{"surface_id": "booking", "op_id": "call_def"}

200 OK
{"instance_id": "9f1c…", "revision": 2, "item_id": "…"}
```

```
GET /v1/sessions/{session_id}/a2ui/surfaces/{instance_id}/mutations

200 OK
{"instance_id": "9f1c…", "items": [...a2ui_surface_mutation items...]}
```

Every A2UI route answers `404` while the `a2ui` feature is off. The runner
calls `render` and `close` for the `sys_a2ui_render` and `sys_a2ui_delete`
tools; both need LEVEL_EDIT. `render` validates the batch against catalog
`urn:omnigent:a2ui:catalog:basic-subset:v1` and records one
`a2ui_surface_mutation` item per affected instance. A retry with the same
`op_id` and the same messages returns the original result without new
items; reusing the `op_id` with other messages is a `VALIDATION_FAILED`. Only
`tool` producers are accepted. With `wait: true` the response carries a
`waiter_id`, registered before any client can see the surface; the batch needs
a Button with an event action reachable from `root` outside any List
template, or it fails with `WAIT_UNREACHABLE`; a session can have at most 50
waits open, past which it fails with `LIMIT_EXCEEDED`. Error codes are
`VALIDATION_FAILED`, `LIMIT_EXCEEDED`, `WAIT_UNREACHABLE` and
`WAIT_UNSUPPORTED`. `close` appends a `closed: true` item with no messages;
the surface stays in the transcript, read-only.
Bodies are capped before parsing, at 80 KiB for `render` (the 64 KiB call
limit plus 16 KiB) and 4 KiB for `close`; a larger one, with or without a
`Content-Length`, gets `413` with code `PAYLOAD_TOO_LARGE`.

`mutations` returns an instance's items in revision order, at most 201 (200
changes and the closing item), for
clients hydrating a surface whose creation is outside the loaded window. It
needs LEVEL_READ and returns `404` for an instance the session's registry
doesn't know (for example one copied into a fork).

```
POST /v1/sessions/{session_id}/a2ui/surfaces/{instance_id}/actions
{"action_id": "3f2a…32 hex", "revision": 3, "component_id": "submit",
 "name": "submit", "context": {"date": "2026-12-04"}}

200 OK
{"action_id": "3f2a…", "status": "accepted", "delivery": "message",
 "action_cursor": 4}

409 Conflict
{"error": {"code": "CONSUMED", "message": "…", "revision": 3,
           "action_cursor": 4}}
```

A user's action on a live surface; it needs LEVEL_EDIT. The checks run in
this order: an exact retry of an `action_id` returns the original `200` body,
even after the surface changed; an unknown instance is `404`, a display-only
(MCP) one `403`; the same `action_id` for a different action is `409`
`ACTION_ID_REUSED`; a closed session or surface, or a `revision` that isn't
current, is `409` (`CLOSED`, `STALE_REVISION`); then the component must declare the action and
the context must match its keys, types and producer-fixed values (`422`
`UNDECLARED_ACTION`, `CONTEXT_MISMATCH`, `FIXED_VALUE_CHANGED`); a context
over 12 KiB, or a request body over 16 KiB (refused before it is parsed), is
`413` `PAYLOAD_TOO_LARGE`; every button is one-shot per revision (`409`
`CONSUMED`). A new, valid action then meets the session's input policies as
the message it becomes, whichever way it is delivered: a deny, or an ask, since
no one can approve it, is `403` `POLICY_DENIED`, and policies that can't be
checked are `503` `POLICY_UNAVAILABLE`. Either way the button stays unused, so
the press can be retried. `delivery` is `tool_result` when an open waiter
takes the action, else `message`: the server posts a host-generated message to
the session, attributed to the submitter, under a stable id derived from the
`action_id`. Viewers get a transient `a2ui.action.accepted` event
(`instance_id`, `action_id`, `component_id`, `revision`, `action_cursor`).

```
POST /v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait
{"timeout_s": 180.0}

200 OK
{"status": "action", "action": {"action_id": "3f2a…", "surface_id": "booking",
 "instance_id": "9f1c…", "name": "submit", "component_id": "submit",
 "context": {...}, "submitted_by": "alice@example.com", "summary": "…"},
 "lease": 2}
{"status": "still_open", "action": null, "lease": null}
```

```
POST /v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/ack
{"lease": 2}

200 OK
{"delivered": true}
```

```
POST /v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/release
{"reason": "interrupt", "lease": null}

200 OK
{"released": true, "redelivered_action_id": null}
```

The runner long-polls `wait` for a `wait: true` render; it returns an action
accepted before the call at once. After `timeout_s`, capped at 240 seconds,
the waiter closes and `still_open` comes back, so later actions arrive as
messages. `ack`, with the `lease` that came back with the action, records
it as delivered once the runner returns it as the tool result; `delivered` is
false when the claim already passed on, for example to the recovery sweep.
Only a runner whose harness never records the tool output in the transcript
(Codex-native) sends it. A native harness doesn't cancel a tool call when its
turn stops, so the server closes the session's open waiters when it learns the
turn stopped or ended: a Stop or session stop from a client, a harness's
`external_session_interrupted`, or an `external_session_status` idle edge with
`turn_completed`. A later action then arrives as a message, and the abandoned
call's wait returns `still_open`. A Codex child thread or side chat calls
through the relay of the session running its Codex process, so when one stops,
that session's open waiters close too, including any its own turn holds. `release` closes the waiter when the tool call ends early, for
example on interrupt; an action it had already claimed is redelivered as a
message with the same `action_id`. A call that sent `ack` but couldn't return
the action names the ack's `lease`: the delivery is taken back, and the message
notes it may duplicate the tool result. A later delivery has its own lease, so
a replayed release can't take it back. A wait also ends, closing its waiter, once
the session is closed; an action that had claimed the waiter is then withdrawn,
not returned. All three need LEVEL_EDIT, and a body over
4 KiB gets `413` `PAYLOAD_TOO_LARGE` before it is parsed. A claimed tool result
that is never acknowledged is recovered by a server sweep: one whose output is
in the transcript, the session's own or one of its 20 newest child sessions'
(a native subagent calls through its parent's relay but records its output in
its own session), is recorded as delivered, and any other is redelivered as a
message noting it may duplicate an earlier tool result.
A message that fails to post is retried after 30 seconds, doubling per failure
up to 30 minutes; an action still undelivered a day after it was accepted is
dropped. A session that won't take the message drops the action at once: one
that is closed, one where another author's
message already holds the action's stable id, and one that records the
message without accepting it, as a native session whose terminal can't start
does, which a retry would copy.

### Fork Session

```
POST /v1/sessions/{source_id}/fork
Content-Type: application/json

{
  "title": "Exploring alternative approach",   // optional
  "up_to_response_id": "resp_abc123"           // optional
}

Request body matches `SessionForkRequest`:

  title (string | null, optional)
    Title for the forked session. When null or omitted, the server
    derives "Fork of <source_title>".

  up_to_response_id (string | null, optional)
    Truncation point for the copied history ("fork from this
    response"). When set, only items up to and including the last
    item of that response are copied; items after it are dropped
    from the fork. A truncated fork into a native target rebuilds
    its transcript from the truncated items instead of resuming the
    source's full native transcript. When null or omitted, the full
    history is copied.

  side_chat (boolean, default false)
    Creates the fork as a side chat: hidden from the session list,
    listed by `GET /v1/sessions/{source_id}/side_chats`, and allowed
    only for the owner of the source's root session (403 otherwise).
    The fork records the source response it branched from in the
    `omnigent.side_chat.source_response_id` label only when
    `up_to_response_id` is given (a side chat from that response, copying
    history only up to it). The list endpoint returns it as
    `source_response_id` on each entry (null when the side chat was not
    started from a response), so clients can link a response to its side
    chats. Only the owner gets any entries.

  host_type (string, "external" | "managed", default "external")
    How the fork's host is obtained. `"external"` (the default, and
    the pre-existing behavior): the fork is created unbound and the
    caller binds compute afterwards. `"managed"`: the SERVER
    provisions a sandbox host for the fork from its `sandbox:`
    config, exactly as a `host_type: "managed"` create does — same
    background launch, same `host_id` / `workspace` null in this
    response until the sandbox host registers. The sandbox is
    registered to the FORKING caller, so it resolves that user's
    credentials, never the source session owner's.

  sandbox_provider (string | null, optional)
    Which configured sandbox provider to provision (one of the
    server's `sandbox_providers`); null takes the server's first.
    Only valid with `host_type: "managed"` (422 otherwise).

  host_id (string | null, optional)
    Id for the fork's new sandbox host: 32 lowercase hex characters,
    sent only when `GET /v1/info` reports
    `request_managed_sandbox_host_id`. Recorded in the
    `omnigent.sandbox.requested_host_id` label until the host binds;
    null lets the server mint one. Only valid with
    `host_type: "managed"` (422 otherwise).

  workspace (string | null, optional)
    Git repository URL, optionally `#<branch>`, cloned into the
    fork's sandbox as its working directory. Omitting both workspace
    fields inherits every repository the source session recorded, so
    cloning a sandbox session preserves all of its checkouts; an
    explicit null gives the fork an empty sandbox. Only valid with
    `host_type: "managed"` (422 otherwise) — an external fork's
    directory is chosen when it binds a host.

  workspaces (array of strings | null, optional)
    Repository URLs, each optionally `#<branch>`, replacing the source's
    selection. Send only when `GET /v1/info` reports
    `session_fork_workspaces: true`; older servers reject this field.
    Without it, use `workspace` for zero/one repository, omit both fields
    to inherit unchanged repositories, and require a server upgrade for
    changes to a multi-repository selection.
    Accepts up to 10 repositories. Several repositories require
    a sandbox provider with `multi_repo` support and are cloned as siblings;
    the session starts in their parent directory. Sending `[]` or null
    starts an empty sandbox. Mutually exclusive with `workspace`, including
    explicit nulls. Only valid with `host_type: "managed"` (422 otherwise).

    The source's recorded-repository labels are never copied onto the
    fork: the fork records whichever repositories it actually resolved
    (none, for an empty sandbox or an external fork), so a later
    sandbox relaunch re-clones the fork's own repositories rather than
    the source's.

201 Created — body matches `SessionResponse` (status "idle",
  items are the deep-copied items from the source session).

400 Bad Request — source session is a sub-agent session, has
  no agent binding, up_to_response_id names no response in
  the source session, or a managed fork asks for a sandbox this
  server has not configured, or requests multiple repositories on a
  provider that supports only one
404 Not Found — no session with that source_id, or the source's
  agent row is missing
409 Conflict — host_id names an existing host, or its
  `managed-<first 8 hex>` name is already taken
422 Unprocessable Entity — host_id / sandbox_provider / workspace(s) without
  `host_type: "managed"`, a malformed host_id, or a managed
  workspace that is not a repository URL, both workspace fields supplied,
  or more than 10 repositories in workspaces
```

Creates a new session by deep-copying every item from the source
session. The server also clones the source's agent (new agent ID,
same bundle and config) so the fork can be reconfigured independently.
Unless `host_type: "managed"` is requested, the forked session is
**not** bound to a runner — clients must `PATCH /v1/sessions/{id}`
with `runner_id` before posting events, the same way they bind a
runner after resuming an existing session.

The fork's bound agent is always that session-scoped clone, never the
built-in it derives from. A managed fork's runner therefore carries no
built-in agent classifier, so an admission policy keyed on one does not
match it.

The response is a full `SessionResponse` snapshot of the fork — same
shape as `GET /v1/sessions/{id}` — with status `"idle"` and all
copied items in chronological order. Clients must bind a runner
before opening the fork's SSE stream or posting events.

### Move Session to a New Sandbox

```
POST /v1/sessions/{session_id}/managed-host
Content-Type: application/json

{
  "sandbox_provider": "modal",                          // optional
  "host_id": "0123456789abcdef0123456789abcdef",        // optional
  "workspace": "https://github.com/org/repo#main"       // optional
}

Request body matches `SessionManagedHostRequest`. Each field means what
it does on a `host_type: "managed"` fork:

  sandbox_provider (string | null, optional)
    Which configured sandbox provider to provision; null takes the
    server's first.

  host_id (string | null, optional)
    Id for the new sandbox host: 32 lowercase hex characters, sent
    only when `GET /v1/info` reports `request_managed_sandbox_host_id`.
    Recorded in the `omnigent.sandbox.requested_host_id` label until
    the host binds; null lets the server mint one.

  workspace (string | null, optional)
    Git repository URL, optionally `#<branch>`, cloned into the
    sandbox as the session's working directory; null gives the
    session an empty sandbox.

202 Accepted — body matches `SessionResponse`, with `host_id` and
  `workspace` null and `sandbox_status` reporting the launch.

400 Bad Request — the session is a sub-agent or side chat, has no
  agent binding, already runs in a sandbox, or asks for a sandbox
  this server has not configured or whose provider manages sandbox
  profiles
403 / 404 — the caller does not own the session, or (403) the server's
  nested-agent destination policy keeps this session off new sandboxes
409 Conflict — a runner is still bound, the session has no host to
  move from (it may already be moving), its host or runner changed
  while the move ran, or host_id names a host already in use
422 Unprocessable Entity — a malformed host_id, or a workspace that is
  not a repository URL
```

Servers that support this route report `move_to_managed_sandbox` on
`GET /v1/info`; clients should not release a session's runner for a
move on a server that doesn't. A provider takes a moved session only if
its `sandbox_provider_capabilities` entry reports `accepts_session_move`
(one that manages sandbox profiles doesn't); treat a provider that
doesn't say as one that can't.

Moves an existing session onto a new server-provisioned sandbox — the
sandbox counterpart of `POST /v1/hosts/{host_id}/runners`. Release the
session's runner first with `PATCH /v1/sessions/{id}` and
`{"runner_id": ""}`. The call then claims the session against the
binding it checked, so a runner bound or a host changed in the
meantime, or a concurrent move, makes it fail with 409. The claim stays
on the session until the sandbox's runner replaces it; meanwhile a host
launch is refused, a message is held for the sandbox, and
`PATCH /v1/sessions/{id}` with a `runner_id` returns 409, on every
replica. Only the move releases its claim, after it has settled the
session; a claim over an hour old is left by a server that stopped
mid-move, and `PATCH` may clear it, marking messages held for that move
not sent. The call clears the session's host,
workspace and branch, drops any earlier sandbox's
`omnigent.sandbox.repo*` and `omnigent.sandbox.requested_host_id`
labels, and registers the sandbox to the caller. Like a managed fork,
the request should be routed by the new sandbox's `host_id`, where the
launch connects. A failed launch leaves the session unbound with the
reason in `sandbox_status`, and held messages are reported as not
delivered, before the claim is released. When the sandbox's host
connects to another replica, the claim is handed over for that replica
to start the runner; if another host binds the session then, that
binding wins: the sandbox is torn down without failing the session, and
held messages are marked not sent. A request the server refuses
restores the previous binding and labels, and releases the claim. Files
don't move with the session; the transcript does.

### Rewind Session

```
POST /v1/sessions/{session_id}/rewind
Content-Type: application/json

{"item_id": "msg_abc123"}

200 OK — {"session_id": "conv_new", "prompt": "<the prompt's text>",
  "attachments": [{"type": "input_image", "file_id": "file_new",
  "filename": "diagram.png"}]}

400 Bad Request — the session's harness is not claude-sdk or
  claude-native, item_id is not one of its user prompts, it is a
  sub-agent or side-chat session, a turn is running or a message is
  still reaching its runner, or the kept history has a file the
  session's harness cannot open
400 Bad Request, code `wrong_replica` — its runner is connected to
  another server replica; retry so the request reaches that replica
403/404 — the caller does not own the session
409 Conflict — the session is already moving to a new session (a
  /clear or /rewind in progress), or its host went away during the
  rewind; retry once it settles
503 Service Unavailable — neither its runner nor its host can take
  the new session
```

Continues a Claude session from just before one of its prompts. The
server forks the session with only the items positioned before
`item_id` (rewinding to the first prompt keeps none), binds the fork to
the source's host, workspace and live runner (host only when the runner
is offline, so the next message relaunches it there), and keeps the
source's title, labels, model, effort and launch arguments. A
claude-native fork rebuilds Claude's transcript from the kept items.
The source keeps its full history and gets a notice linking to the fork;
live viewers follow via `session.superseded` with `reason: "rewind"`.
Clients put `prompt` back in the composer, with `attachments`: the
prompt's files as the fork's own copies (a fork copies every source
file), readable from the fork's `resources/files/{file_id}/content`. An
image or document the prompt carried inline (no stored file, e.g. after
an import) comes back as its `image_url` or `file_data` data URI
instead, with `file_id: null`, for the client to upload on send.
`attachments_incomplete: true` means some attachments could not be restored,
including missing files or failed lookups. Clients should warn the user to
attach them again before sending; the new session is still usable.
Rewinding never rolls back files on disk. `GET /v1/info` reports
`session_rewind: true`, which also means
`GET /v1/sessions/{id}/items?type=message` filters items by type.

### Read Fork Repository Branch Suggestions

`GET /v1/sessions/{session_id}/resources/repository-branches` requires session
read access and returns the managed repositories in their original launch order:

```json
{"repositories": [{"url": "https://github.com/org/repo", "branch": "feature", "pushed": true}]}
```

Repository URLs and checkout paths come from server-owned launch metadata; this
endpoint accepts no paths or URLs. It inspects the existing workspace through
the runner or connected host without waking a sandbox, fetching, or changing Git
state. `pushed` means the current branch exists at its original clone URL, not
that all local commits or working-tree changes are pushed. It is `false` only
when the remote confirms the branch is absent. Detached HEADs, an unavailable
workspace, or a failed remote check produce `null` values so clients can retain
the original selection. Non-managed sessions return an empty repository list.

### Stream Session

```
GET /v1/sessions/{session_id}/stream

200 OK
Content-Type: text/event-stream

event: session.status
data: {"type":"session.status","data":{"status":"running"}}

event: session.input.consumed
data: {"type":"session.input.consumed","data":{"queued_item_id":"...","type":"message", ...}}

event: response.output_item.added
data: {"type":"response.output_item.added","item":{...}}

event: response.output_text.delta
data: {"type":"response.output_text.delta","delta":"Hello"}

...

event: response.completed
data: {"type":"response.completed","response":{...}}

event: session.status
data: {"type":"session.status","data":{"status":"idle"}}

data: [DONE]

404 Not Found — no session with that id
```

**Live tail only.** No `starting_after` parameter, no replay of past
events, no sequence numbers exposed on the wire. Reconnecting clients
reconcile via the snapshot endpoint — see "Reconnect Contract".

The stream stays open until the client disconnects or the conversation
is closed; events flow in publish order. Multiple subscribers to the
same session receive the same events. The stream terminates with
`data: [DONE]\n\n`.

### Stream Events

**Single source of truth: [`openapi.json`](../../openapi.json)** at
the repo root. Every SSE event the server emits to clients is
modeled as a typed Pydantic class in
`omnigent/server/schemas.py`; the discriminated union
`ServerStreamEvent` ties them together, and `scripts/dump_openapi.py`
materializes that union into the OpenAPI 3.2 spec under
`components.schemas.ServerStreamEvent` (referenced from the SSE
routes via the `itemSchema` keyword).

The tables below are derived / illustrative — for canonical wire
shapes, field defaults, and schema constraints consult `openapi.json`
or the per-event Pydantic class docstrings.

Two families coexist on the stream:

**Session-scoped (`session.*`)** — wrap the underlying response
stream and surface queue/interrupt semantics.

| Event | Pydantic class | Wire shape (illustrative) |
|---|---|---|
| `session.status` | `SessionStatusEvent` | `{type, conversation_id, status: "running" \| "waiting" \| "idle" \| "failed", background_agents?: BackgroundTaskInfo[]}` |
| `session.reasoning_effort` | `SessionReasoningEffortEvent` | `{type, conversation_id, reasoning_effort: string \| null}` |
| `session.collaboration_mode` | `SessionCollaborationModeEvent` | `{type, conversation_id, mode: string}` |
| `session.codex_approval_mode` | `SessionCodexApprovalModeEvent` | `{type, conversation_id, approval_mode: "ask-for-approval" \| "approve-for-me" \| "full-access" \| "read-only"}` |
| `session.background_tasks` | `SessionBackgroundTasksEvent` | `{type, conversation_id, background_task_count: int, background_tasks: BackgroundTaskInfo[]}` |
| `session.input.consumed` | `SessionInputConsumedEvent` | `{type, data: {queued_item_id, type, data, position}}` (nested envelope) |
| `session.interrupted` | `SessionInterruptedEvent` | `{type, data: {requested_at, queued_item_id?: null}}` (nested envelope) |
| `session.created` | `SessionCreatedEvent` | `{type, conversation_id: <parent>, child_conversation_id, agent_id, ...}` — emitted on the PARENT session's stream when a sub-agent is spawned. |

> **Note on `session.input.consumed`:** This event name and payload
> may change in a future revision; clients should isolate the
> constant rather than hardcoding it. Importing
> `SessionInputConsumedEvent` from
> `omnigent.server.schemas` is the supported pattern.

**Response (`response.*`)** — emitted by the executor (and the AP
streaming routes for the lifecycle events). The session stream
multiplexes them; the per-response stream emits them directly.

| Event | Pydantic class |
|---|---|
| `response.created` | `CreatedEvent` |
| `response.queued` | `QueuedEvent` |
| `response.in_progress` | `InProgressEvent` |
| `response.completed` | `CompletedEvent` |
| `response.failed` | `FailedEvent` |
| `response.incomplete` | `IncompleteEvent` |
| `response.cancelled` | `CancelledEvent` |
| `response.output_text.delta` | `OutputTextDeltaEvent` |
| `response.output_item.done` | `OutputItemDoneEvent` |
| `response.output_file.done` | `OutputFileDoneEvent` |
| `response.reasoning.started` | `ReasoningStartedEvent` |
| `response.reasoning_text.delta` | `ReasoningTextDeltaEvent` |
| `response.reasoning_summary_text.delta` | `ReasoningSummaryTextDeltaEvent` |
| `response.retry` | `RetryEvent` |
| `response.error` | `ErrorEvent` |
| `response.compaction.in_progress` | `CompactionInProgressEvent` |
| `response.client_task.cancel` | `ClientTaskCancelEvent` |
| `response.heartbeat` | `HeartbeatEvent` |
| `response.elicitation_request` | `ElicitationRequestEvent` |
| `response.elicitation_resolved` | `ElicitationResolvedEvent` |

See the per-class docstring in `omnigent/server/schemas.py` for
the canonical wire shape and field types of each `response.*` event.
When a child/sub-agent elicitation is mirrored into an ancestor stream,
`response.elicitation_request.params.target_session_id` is the child
session whose resolve endpoint must receive the verdict.
`response.elicitation_resolved` carries `action` when a human verdict
settled the prompt (answered in another tab, the inbox, or the approve
page) and `reason: "unanswered"` when the hook stopped waiting before
anyone answered; a clear with neither means the prompt was answered
in the native terminal, where the verdict is not observable.

### Reconnect Contract

The session API has **no replay machinery**. To reconnect to a
session after a disconnect:

1. **Open the SSE stream** (`GET /v1/sessions/{id}/stream`). The
   stream is registered eagerly at session create and survives
   across turns, so subscribing is safe at any point in the session
   lifecycle — including before the first turn starts.
2. **GET the snapshot** (`GET /v1/sessions/{id}`).
3. **Dedupe items between the snapshot and the stream by item id.**
   Items in `snapshot.items` that also appear in stream events are
   the same item — drop the duplicate. Server-issued IDs are stable.

Opening the stream BEFORE the snapshot is still recommended so no
events fire in the gap, but because the stream queue stays alive
across turns, transient races during reconnect are bounded to the
in-flight HTTP roundtrip rather than the full turn duration. Clients
should rely on `session.input.consumed` events and item-id dedupe
against the snapshot to reconcile accepted inputs.

User message items and `session.input.consumed` may carry `origin` (for example,
`"loop"`). It identifies a generated prompt: it can label the message, but must
not acknowledge an unrelated human send via FIFO. Reconnect should reconcile
snapshot-replayed entries by `pending_inputs` ids, since native transcript text
can differ from the submitted content.

Native slash-command receipts carry `cleared_pending_id`: a string names the
acknowledged entry; null means the server correlated no pending entry (including
expired correlation); absent means a legacy receipt. A client may reconcile a
unique, accepted local command by text when its id is unavailable, but should
preserve ambiguous duplicates and unsent drafts. Correlation is ephemeral.

Native shell-mode inputs (`!cmd`) settle when the matching `terminal_command`
input is persisted. Its output does not acknowledge an input, and no
`session.input.consumed` event is emitted for the shell command. Clients should
remove only the submission named by the input's server-owned `submission`:
`{"pending_id": "...", "stable_id": "..."}`. `pending_id` names the queued entry;
`stable_id`, when supplied by the sender, also correlates an optimistic bubble
before the POST response arrives. This identity is persisted with the item and
included in live events and history, so reconnect can acknowledge a missed input.
Forwarded shell submissions retain correlation beyond the pending-entry cleanup
timeout while awaiting their mirror, under the existing queue cap. Active-pending
eligibility still expires after ten minutes and ends on an identity-linked failure,
rejection or cancellation. A runner turn completing after typing into the native CLI
does not establish shell execution. Retained correlation alone does not keep a
session working or replay a bubble.
A sufficiently delayed command can therefore disappear from a reload's pending list
while its later terminal record still acknowledges the original submission.
An empty `submission: {}` means no web submission was correlated to the record. Missing
`submission` means a legacy record; clients must not infer history acknowledgements
from command text. Output items carry no submission identity. During a mixed-version
rollout, an older client can retain that bubble until refreshing its snapshot;
an older server can still report the command as `native_prompt_not_recorded`.
Updated clients preserve later bubbles when that older server's receipt arrives.

Reconnect settlement covers the fetched history window. The fresh-window fallback
loads only the newest 100 items; a terminal input older than that window cannot
acknowledge an outstanding bubble through this recovery path. Paging older history
currently renders those records without repeating shell settlement. Correlation
before terminal persistence uses command text. Non-retired identical shell
submissions take precedence over retired ones, including a match held for
persistence. Retired entries remain fallback correlation when no non-retired
match exists. Queue and interruption ordering apply within the non-retired
group; retired entries do not count as intervening inputs. Age alone does not
prove command loss. A silently lost command and a delayed one are
indistinguishable by text, as are a retired command's late
mirror and a newer identical submission. Persisted identity records that
matching decision; it does not prove that the named submission executed.

### Sessions Typical Flow

```
1. Client creates a session with an uploaded agent bundle
   -> POST /v1/sessions multipart {metadata, bundle}
   -> 201 {"session_id": "conv_abc123"}

2. Client binds the registered runner
   -> PATCH /v1/sessions/{id} {"runner_id":"runner_abc123"}
   -> 200 session snapshot with runner_id set

3. Client opens the SSE stream
   -> GET /v1/sessions/{id}/stream
   -> events flow: session.status -> session.input.consumed
      -> response.* deltas -> response.completed -> session.status (idle)

4. Client sends a user message
   -> POST /v1/sessions/{id}/events {type:"message", data:{...}}
   -> 202 {"queued": true}
   -> existing SSE stream emits events for the turn

5. Client loses connection (laptop close, network flap)
   -> agent continues processing server-side

6. Client reconnects:
   a. Open new GET /v1/sessions/{id}/stream  (subscribe FIRST)
   b. GET /v1/sessions/{id}                  (snapshot SECOND)
   c. Dedupe items between snapshot and stream by item id

7. Client interrupts a running agent
   -> POST /v1/sessions/{id}/events {type:"interrupt"}
   -> 202 {"queued": false}
   -> stream emits both response.incomplete (reason:user_interrupt)
      and session.interrupted, then session.status:idle
```

---

## Not Yet

- `PUT /api/agents/{id}` — update agent (new bundle)
- Stream resumption on GET (sequence_number-based reconnection)
- Authentication
- Rate limiting
- User filtering on conversation list (by metadata, dedicated user field, or auth identity)
- Conversation update metadata (beyond title)
- Search across conversations (full-text search over message content)
- Multi-user identity (`user` field on requests/items to attribute messages in shared conversations)
- `logprobs` on `output_text` content blocks (optional, used with `top_logprobs`)
- `metadata` on sessions / tasks — caller-attached key-value pairs (max 16 keys, keys ≤64 chars,
  values ≤512 chars).
- `purpose` field on file uploads (e.g. `"input"`, `"fine-tune"`)
- Audio input (`input_audio` content type)
- Additional output item types: `image_generation_call`, `web_search_call`, `file_search_call`,
  `code_interpreter_call`, `mcp_tool_call`, `computer_call`, `local_shell_call`, `apply_patch_call`,
  `compaction`
