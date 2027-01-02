# Long-term memory

Omnigent agents can have long-term memory that persists across sessions,
harnesses, models and forks. Something saved from a Claude Code session can be
recalled from a later Codex session, or after forking to another model.

Memory is off by default. Turn it on for a server with `OMNIGENT_FEATURES=memory`.
While it is off, agents get no memory tools and no startup note, and runners make
no calls to the memory routes.

## With memory off

A harness's own memory stays on the machine that ran the session. When Claude
Code is asked to remember something, it saves the note in its auto memory under
`~/.claude/projects/<project>/memory/` (or under `$CLAUDE_CONFIG_DIR`), keyed by
the project's path on that machine. A later session on the same host and in the
same project directory gets the note back. A session in another project, on
another host or in a fresh sandbox whose home starts empty does not. Codex's own
memories work the same way: Codex sessions read them from the host's `~/.codex`
(or `$CODEX_HOME`). To keep what an agent remembers across hosts and sandboxes,
turn Omnigent memory on.

## Tools

With memory on, every agent gets these tools unless its spec sets
`tool_groups.memory: false`. `memory_search` is offered only when the server's
backend can search (see [Backends](#backends)):

| Tool | Does |
| --- | --- |
| `memory_search` | Rank saved memories against a query, optionally under a path prefix |
| `memory_get` | Read one memory by path |
| `memory_list` | List paths and one-line summaries, without the full text, a page at a time |
| `memory_write` | Save a memory at a path, replacing any memory already there |
| `memory_delete` | Delete a memory |

An agent that already has a local tool or MCP server with one of these names
keeps it and doesn't get memory. For a Python tool file, that includes any name
the file defines at module scope, including inside module-level `if`, `try` or
`with` blocks. Setting
`tool_groups.memory: true` on such an agent is an error. Tools passed in an API
request follow the usual rule for framework tools: with memory on, the memory
tool replaces a request tool of the same name.

A memory is markdown text of up to 16,000 bytes (UTF-8) at an absolute path,
with an optional one-line description. Path segments use letters, digits, spaces,
`-`, `_` and `.`, and don't start or end with a space.

When a Claude Code, Codex or Pi session starts, its startup instructions get a
short note on using these tools and on what to save:

- under `/user/<topic>`, who the user is and how they like to work;
- under `/feedback/<topic>`, corrections the user gave and approaches they
  confirmed, with why;
- under `/projects/<repo>/<topic>`, project context the code and history don't show;
- under `/reference/<topic>`, where to find things outside the project.

It tells the agent to skip what the code, git history or the repository's
instruction files already say, to update an existing memory rather than add a
near-duplicate, and to check old project facts against the code. It names the
session's project: the repository name of the `origin` remote, or else the main
checkout's directory name, so every machine, clone and worktree of a repository
uses the same `/projects/<repo>` path.

The note ends with an index of up to 100 saved memories (about 8,000
characters): each memory's path, its description shortened to one line of up to
120 characters, and the date it was last updated. The session's project comes
first, then `/user` and `/feedback`, then the rest. A model wrote the paths and
descriptions, possibly from untrusted input, so the index is a quoted JSON list
under a note that it is data, not instructions, and descriptions lose line
breaks and formatting characters. Contents are left out; the agent reads a
memory with `memory_get`, whose result, like the other tools', shows dates
rather than timestamps. The index is built once per launch, so a memory saved
later in the session is found with `memory_list`, or `memory_search` where the
backend can search.

Claude Code has its own machine-local auto memory. In a session with Omnigent
memory on, Claude Code launches with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, so the
agent keeps one set of memories. Its existing notes stay on disk, unused in those
sessions. A value already set in the runner's environment is kept.

Codex has its own machine-local memory too, off unless the user enabled it. In a
session with Omnigent memory on, Codex launches with `features.memories=false`,
so it neither loads its notes nor writes new ones. Its existing notes stay on
disk as well.

## Whose memory it is

Memory belongs to the signed-in user. The server derives the owner from the
authenticated request; neither the agent nor the request body can name another
owner. In single-user mode every session shares the `local` user's memory.

The memory tools are refused in a session that is shared with anyone who can add
input (a `COMMENT` or `EDIT` grant, or higher), because the collaborator's turns
would run with the owner's memory. Read-only sharing is unaffected. An embedded
server with sign-in but no permission store can't check this, so it refuses memory
tool calls.

## Backends

The tools call the server's `/v1/memory` routes, which use one configured
backend.

| Backend | Selected by | Notes |
| --- | --- | --- |
| SQLAlchemy | Default | Stores memory in the server database (`--database-uri`). Lists in path order. No search, so agents don't get `memory_search` |
| Hindsight | `--memory-backend hindsight`, or `memory.backend: hindsight` in the config file (used by `omnigent server --background`, Docker, and Databricks Apps) | Needs `pip install 'omnigent[hindsight]'` (or `--build-arg OMNIGENT_EXTRAS=hindsight` for the Docker server image) with `hindsight-client` 0.5.0 or later. One Hindsight bank per user and one document per path; lists most recently updated first; search uses Hindsight's recall |
| Databricks Managed Memory | `--memory-backend databricks`, or `memory.backend: databricks` in the config file (used by Docker and Databricks Apps) | Needs `pip install 'omnigent[databricks]'` (or `--build-arg OMNIGENT_EXTRAS=databricks` for the Docker server image), an existing Managed Memory store, and server credentials with `WRITE` access. Supports ranked search |

Hindsight is configured in the server config file. The API key is a secret
reference resolved on the server, never written into agent specs:

```yaml
memory:
  backend: hindsight
  hindsight:
    api_url: https://api.hindsight.vectorize.io   # optional; defaults to Hindsight Cloud
    api_key: env:HINDSIGHT_API_KEY                # or keychain:<name>
```

### Databricks Managed Memory

Configure the OSS server to use a separately provisioned Managed Memory store:

```yaml
memory:
  backend: databricks
  databricks:
    workspace_host: https://workspace.example.com
    store_id: support-memory                 # bare ID, without memory-stores/
    namespace: support-oss                   # stable identifier for this deployment
    auth_type: oauth-m2m
    # profile: memory-service                # optional SDK profile
```

For OAuth M2M, supply `DATABRICKS_CLIENT_ID` and `DATABRICKS_CLIENT_SECRET` through
the server's secret environment. Keep credentials out of this YAML and agent
specs. For workload identity, use a Databricks SDK-supported federation method;
for example, set `auth_type: env-oidc` and supply `DATABRICKS_CLIENT_ID` and
`DATABRICKS_OIDC_TOKEN` on the server, with the corresponding Databricks federation
policy already configured. The SDK obtains and refreshes access tokens.
For a long-running workload, its subject credential must also stay fresh. Use a
rotating token provider, such as `file-oidc` with a refreshed token file, rather
than relying on a one-time exported OIDC token indefinitely.

`workspace_host`, `profile`, and `auth_type` are optional selectors for SDK unified
authentication. A named profile follows SDK precedence: ambient `DATABRICKS_*`
variables can override profile fields. Use a dedicated server environment and
select the intended authentication type when multiple credentials are present.

An administrator must grant the server identity `WRITE` permission on the Managed
Memory store (`WRITE` includes `READ`). Omnigent checks store access and effective
permission at startup and fails if configuration, authentication, or access is
unavailable. It does not create stores, change grants, or fall back to local memory.
The workspace must have the Managed Memory store-permission APIs enabled.

End users sign in to Omnigent normally. They do not need Databricks identities or
access to the backing Lakebase. The server uses its configured identity for every
backend request and derives an opaque `actor_id` from the namespace, local
workspace, and authenticated user. Agents and API request bodies cannot choose
another actor. Existing restrictions on memory tools in shared sessions still apply.

Keep `namespace` stable across replicas and restarts. Use a different namespace
for independent OSS installations sharing a store; changing it makes the previous
partition inaccessible through that configuration. This backend uses deterministic
entry IDs and cross-session memories in its partitions. Only Omnigent should
write those partitions; this does not import or share a user's Managed Omnigent
memories. Backend selection does not migrate existing SQLAlchemy or Hindsight data.

Enable the existing memory feature and start the server:

```sh
OMNIGENT_FEATURES=memory omnigent server --config server.yaml
```

To verify a deployment, sign in as two Omnigent users. Save a memory as the first,
then read, list, search, replace, and delete it through the memory tools. The
second user's list and search must not contain it. Restart with the same namespace
and confirm that retained memories remain available. Switching to a different
namespace should present a separate empty partition.

Deployments that embed the server pass any `MemoryStore` implementation to
`create_app(memory_store=...)`.

A runner offers the tools only when the server it is connected to says memory is
on, so older servers and servers with memory off never show them.

## Migrating from `hindsight_*`

The `hindsight_retain`, `hindsight_recall` and `hindsight_reflect` builtins are
deprecated. A spec that still declares them keeps them, and gets
`tool_groups.memory` turned off (with a warning) so the model sees one memory
system. To move to the memory tools, remove the `hindsight_*` builtins from the
spec and run the server with the Hindsight backend.
