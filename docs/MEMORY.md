# Long-term memory

Omnigent agents can have long-term memory that persists across sessions,
harnesses, models and forks. Something saved from a Claude Code session can be
recalled from a later Codex session, or after forking to another model.

Project memory and personal memory are switched separately:

- **A project's agent memory** is on by default, for existing and new projects. A
  project turns it off in its Project settings (*Agent memory*, for the owner and
  editors; agents can't change it), stored as `config.memory = {"enabled": false}`.
  The switch takes effect without a restart: new sessions pick it up, and running
  sessions on their next reload. It covers the project's shared and role memory,
  working-state notes, role branches, merge-back and the daily memory review (*Daily
  memory review*, off until turned on, and only while agent memory is on). Turning it
  off keeps every memory; they come back when it's turned on again. While it's off the
  project's sessions get no memory tools and no startup note, the branch route
  refuses, and its branches are left alone. For now project memory ignores
  `OMNIGENT_FEATURES`, even `-memory`; a production release should restore a
  server-wide kill switch behind a setting.
- **Personal memory**, a user's own memory outside projects, is off by default and on
  for a server with `OMNIGENT_FEATURES=memory`. While it is off, sessions outside
  projects get no memory tools and no startup note.

`/v1/info` reports `memory` (personal memory is on) and `project_memory` (projects have
theirs unless they switch it off).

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
input (an `EDIT` grant or higher), because the collaborator's turns would run
with the owner's memory. Read-only sharing is unaffected. An embedded server
with sign-in but no permission store can't check this, so it refuses memory tool
calls.

## Branches of a project role

A branch is a second session for one thread of a role's work, started with
`sys_project_identity_branch` or `POST /v1/projects/{id}/identities/{identity}/branches`.
It is numbered per role ("Lead · 01", never reused) and listed under the role in the
project's sidebar folder until it retires. It keeps a private copy of the role's
working state under `/identities/<role>/branches/<session>/`.

A branch never retires with its working state unreviewed. It proposes changes with
`sys_project_working_state_propose`; once it has had no turn for the project's
`branch_idle_hours` (default 72), or is archived, without having proposed, the server
asks it to. If it still hasn't after `branch_merge_grace_minutes` (default 30), or it
is archived, the role's main session gets the differences between the copy and the
main document instead. The branch shows *Merging* until the main session records its
decision with `sys_project_working_state_resolve`; a copy with no differences is
declined as "no changes" without asking. The branch then retires: its session is
archived (its chat stays in history and search) and its own memory is deleted. The
decision stays under `/identities/<role>/merges/<session>`, which only the main
session writes. Without project memory there is no working state to review, so a
finished branch simply retires.

## Backends

The tools call the server's `/v1/memory` routes, which use one configured
backend.

| Backend | Selected by | Notes |
| --- | --- | --- |
| SQLAlchemy | Default | Stores memory in the server database (`--database-uri`). Lists in path order. No search, so agents don't get `memory_search` |
| Hindsight | `--memory-backend hindsight`, or `memory.backend: hindsight` in the config file (the only way for `omnigent server --background`, which rejects the flag) | Needs `pip install 'omnigent[hindsight]'` with `hindsight-client` 0.5.0 or later. One Hindsight bank per user and one document per path; lists most recently updated first; search uses Hindsight's recall |

Hindsight is configured in the server config file. The API key is a secret
reference resolved on the server, never written into agent specs:

```yaml
memory:
  backend: hindsight
  hindsight:
    api_url: https://api.hindsight.vectorize.io   # optional; defaults to Hindsight Cloud
    api_key: env:HINDSIGHT_API_KEY                # or keychain:<name>
```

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
