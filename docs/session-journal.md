# Session journal

Workflows and journals are on by default in 0.25. Add `-workflows` to the server's
`OMNIGENT_FEATURES` and restart the server to disable their APIs, UI and agent
tools. The server's flag also controls tool discovery on separate hosts.
Disabling it leaves saved workflows and journal entries intact.

Every Omnigent session has a **journal**: an append-only record of the plan its
agent follows, where each step stands, and the notes the agent keeps. The agent
reads it to pick up where it left off, after a restart, a context compaction or
the next automation run. People follow its plan in the session's **Tasks** tab.

## What's in a journal

Each entry has an ID, a position (0, 1, 2, … within the session), the time it
was appended, the automation run the session was serving (if any), and an
optional plan step. Entries are never edited, and are deleted only with their
session. A fork carries the journal its history wrote: all of it, or up to where a fork
from an earlier message cuts the history. A side chat starts with none, and so
does a run of an automation that starts from a session.

Forking copies a fixed journal prefix in batches before publishing the new
session. A failed copy removes its staged entries and leaves no partial fork.
For a truncated fork, journal references in the copied transcript select that
prefix, including entries written in the same second. Notes and unchanged plans
write hidden checkpoints; copied references point to the fork's own entries.

| Kind     | Written by | Fields                                                                       |
| -------- | ---------- | ---------------------------------------------------------------------------- |
| `plan`   | agent      | `name`, `steps` (the whole graph), `version` (set by Omnigent), `source`     |
| `status` | agent      | `status` (`started`, `done`, `needs_input` or `failed`) and `text`, for one step |
| `note`   | agent      | `body`: Markdown whose first line is the summary                             |

The newest `plan` entry is the session's current plan; earlier ones stay as
history, numbered v1, v2, …. A plan has a name that says its goal in a few
words, such as "Cut GET /orders p95 by 20%", and a graph of steps, each with a
short, stable ID such as `profile`, a name, an optional goal, and the IDs of the
steps it depends on. A single goal is a one-step plan.

The newest status for a step is its current one:

- `started`: the agent has begun the step itself. It shows as Running while the
  session is working, and as "Started 3h ago" once it's idle.
- `done`: the step achieved its goal. Only `done` lets later steps start, so a
  step stays `started` while something a later step needs is still on its way,
  such as a PR another session will open. The agent says what it waits for and
  checks on it until it arrives.
- `needs_input`: the step needs required data or access that relevant lookups
  could not obtain, a choice between unresolved irreversible external effects,
  or an explicitly required human action. The agent records the blocked
  operation, evidence, attempts, exact input or action needed, and why a
  default or authorized alternative cannot finish it. It cites any approval
  requirement and checks existing authorization first. Routine
  uncertainty and pending CI, jobs or workers do not need this status.
  The agent asks with `sys_workflow_request_input`, which writes the status for
  it, so the question reaches the user's Inbox. It shows as Waiting for you,
  in pink. The tool waits about four minutes for the answer. After that the
  question stays open in the Inbox and chat, the agent ends its turn, and an
  answer (or a dismissal) reaches the session as a `[System: …]` message that
  starts the agent's next turn. An unanswered question expires after a day.
- `failed`: the step's own work failed.

The workflow skill keeps the agent working while any step is ready or started:
it ends its turn only once everything left is done, failed or waiting for the
user, unless told to stop sooner. While a run has work pending, the agent also
keeps a progress timer: `sys_timer_set` repeating every 3 minutes, which brings
it back to the run if its turn ends early. On a server with the
`session_timers` feature on, a top-level session's timer is saved there and
survives the runner restarting. The agent cancels it when the run finishes,
waits only on you, or is stopped. Native Claude Code and Codex run the journal,
timer and `sys_workflow_*` tools without their own permission prompt or auto-mode
check, since a timer's turn has no one to answer either; Claude Code's plan mode
still asks, and explicit approval settings and Omnigent's policies still apply to
them.

A status belongs to a step ID within a run, not to a plan version. Replanning
or saving the plan keeps that progress. Starting another invocation resets it;
the task list reads the run boundary even when it predates the loaded page.

Omnigent records a stable `graph_revision` ID in plan content when step IDs or
dependencies change, or a new invocation starts. Statuses record that revision,
and saving unchanged steps keeps it, so saves and forks preserve completion.
Older plans can omit this metadata or carry `null` when the revision is unknown.
Journal responses resolve the newest plan's legacy graph on read and return its
earliest unchanged position as a numeric `graph_revision`, without changing stored content.
This keeps completion accurate when a client's loaded history skips replans.

Limits: a plan has at most 100 steps and 32 KiB of JSON, and its name at most 80
characters; status text is required except for `started`; a note is at most 4
KiB. Every stored entry is at most 16,383 bytes after compression, and a
session's journal holds at most 10,000 entries: an append past that is refused
with `journal_full`. Step names,
goals, status text and the agent's questions have no length limit of their own;
a goal keeps its line breaks.

The step limit applies to agent plans, saved workflows and workflow runs. A
server operator can change it with `OMNIGENT_WORKFLOW_MAX_STEPS`, a whole number
from 1 to 500, e.g. `OMNIGENT_WORKFLOW_MAX_STEPS=200 omnigent server`. Any
other value is logged and the default of 100 applies. The server reads it on
each write; runners leave the step count to the server, but a runner older than
this setting still refuses more than 100 steps itself. The 32 KiB and
16,383-byte limits still apply, so a raised limit fits more short steps, not
more detail per step. Lowering the limit doesn't change saved workflows: their
names and descriptions stay editable, while a run or a step edit must fit the
new limit, including the plan an automation's next run copies.

Journal content, saved plans and workflow descriptions use bounded binary storage
envelopes. The frame identifies raw plaintext, compressed plaintext, or ciphertext
with its encryption configuration; the stored-byte limit includes the full frame.
Workflow descriptions are capped at 2,000 stored bytes, with the existing limit
of 2,000 characters; saved plans and journal entries are capped at 16,383 bytes.
The OSS stores write plaintext variants. A deployment that enables content
encryption must supply its codec for these stores as well as conversation items;
encrypted rows fail closed without a configured decryptor. The stores encode
content themselves, a batch per call. A deployment encrypts journal content by
overriding `SessionJournalStore._encode_contents` and `_decode_contents`, and
workflow descriptions and plans by overriding `WorkflowStore._encode_texts`
and `_decode_texts`. Each codec returns one value per input, in order, and uses
`compression.encode_encrypted` to frame ciphertext. A workflow list page decodes
all its descriptions and plans in one call; get and update each decode once.
The 2,000-byte description limit and 16,383-byte plan and journal limits count
the full encrypted envelope. Metadata edits leave the stored plan unchanged.

## Agent tools

With workflows enabled, the eight tools make up the `journal` tool group, which every agent has. An agent
spec can drop it with `tool_groups.journal: false` (see
[Tool groups](AGENT_YAML_SPEC.md#tool-groups)).

| Tool                                                               | Does                                                                                                                                                                                                                                                                            |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sys_journal_read(conversation_id?, kind?, step?, cursor?, limit?)` | Returns entries as compact lines, oldest first within the page, and `page.next_cursor` for older ones. With no arguments it reads the caller's newest entries. `kind: "plan"` returns plans with their full graphs. Another session's journal needs read access to that session. |
| `sys_journal_write_plan(name, steps, workflow_id?, description?)`  | Sets the session's plan: its name and the whole graph; returns `{id, position, version}`. `workflow_id` names the saved workflow the plan starts a run of. `description` is a workflow planning chat's proposed workflow description; the server refuses one too large to save as the workflow's. |
| `sys_journal_write_status(status, step?, text?)`                    | Records a step's status. `step` may be left out when the plan has one step. Every status needs every step it depends on to be done first; otherwise the write fails with `step_not_ready`, naming them.                                                                         |
| `sys_journal_write_note(body, step?)`                               | Adds a note.                                                                                                                                                                                                                                                                    |
| `sys_workflow_request_input(step, questions)`                      | Asks the user about a task in the current plan and waits a few minutes for the answer. It marks the task `needs_input` with the first question, raises the questions as an elicitation in the Inbox with the options as buttons, and returns `{answered, answers}`, or `{answered: false, still_open: true}` when no answer came in time; a later answer reaches the session as a message. |
| `sys_workflow_save(name, description, steps)` | Saves a reusable workflow for the session's owner through `POST /v1/workflows`, and returns `{id, name}`, or `name_taken`. The session's current plan is then written again naming the workflow, with no new chat line. The `save-workflow` skill says how to make the steps generic. A save from a session shared with edit or comment access is refused. |
| `sys_workflow_load(workflow)` | Loads one of the owner's saved workflows by ID or name, with its steps. A name with no exact match returns `workflow_not_found` with the closest names. |
| `sys_workflow_list(cursor?, limit?)` | Lists the owner's saved workflows by name, 20 at a time unless `limit` says otherwise (at most 50): each one's ID, name and the start of its description, without steps. `next_cursor` pages to the rest. |

Errors come back as `{"error": …}`: `invalid_entry` (a field failed
validation), `invalid_input` (a question or its task failed validation; a
question needs a current plan that has its task), `entry_too_large` (with
the size and the limit),
`session_not_found` and `session_out_of_tree` (for reads of another session).
`unattended_input_not_allowed` refuses a `needs_input` status or an input
request from an automation or one of its workers, before writing an entry or
raising a question. The agent must decide within the user's authorization or
mark the step `failed` with the blocker, then continue independent work.
A write's retry, for example while the runner's connection to the server
reconnects, returns the entry the first attempt wrote instead of adding another.

## Running a workflow from a session

Pick **Run a workflow** from the composer's **+** menu, in a session or when
starting one, describe the work, and choose **Run workflow**. The workflow goes
straight to the chat. The agent adds discovery when the run needs new
information, such as which PRs to review or the cause of current failures.
An already understood procedure does not need a generic exploration task.
**Review the plan before work starts**, on by default, adds your review before
the work requiring approval, after any read-only discovery needed to form the
plan. If you ask for changes, the agent investigates what the revision needs,
updates the steps and asks again. You can also type `/workflow` and a
description in the composer, for example:

```
/workflow Cut p95 latency of GET /orders 20%; one change per step; open a PR.
```

`/workflow` is a skill Omnigent ships to every agent with the journal tools. The
agent turns the description into a plan, works through it, and records each
step's status as it goes; the Tasks tab shows the plan's steps the moment it's
written. The agent uses the request and journal to resume unfinished work, add
compatible work or follow an explicit replacement request without a routine
confirmation. It discovers missing inputs from context and available tools,
uses reasonable reversible defaults and records important assumptions. It
asks only for the concrete obstacles described under `needs_input`, after
documenting the evidence and completing available independent work. A request
to run a workflow, including an automation's configured request, authorizes
the actions it clearly calls for within that scope and existing permissions;
the agent does not request fresh approval for each step. Explicitly requested
plan reviews still pause for approval. You can steer or stop it in chat at
any time. An agent's own skill named `workflow` takes precedence over Omnigent's.

Pending external work stays `started` while the agent monitors it. Recoverable
failures get bounded retries or an authorized fallback, with checks to avoid
duplicating external actions. An unrecoverable step fails with a reason while
independent work continues. A worker's claimed blocker must meet the same
evidence requirement before the coordinator accepts it.

The agent hands off steps to nested agents rather than its harness's
sub-agents: steps that run at the same time, long work, and steps that are
workflows of their own, such as getting each PR in a stack ready to merge.
Each nested agent is a session of its own, named for its step, where the step
runs as its workflow and you can follow and message it. The agent chooses
where each one runs for the step: on its own host and workspace, in a new
worktree on a host, or in a new managed sandbox, falling back when the server
doesn't offer one. It also chooses the nested agent's harness, model and
reasoning effort for the step's complexity, starting from its own.
For a saved workflow, the agent passes `workflow_id` to `sys_session_create`,
so that session starts with the workflow's plan and appears in the workflow's
runs. That session reports back with `sys_session_message` when its plan
finishes, and the agent also checks on it each time its progress timer fires.
Workers get the relevant inputs, decisions, authorization and limits, and
report blockers to their coordinating session. That session
resolves them or consolidates the remaining human question instead of sending
the user to each worker. With the `sibling_sessions` feature on, these sessions
are grouped with the session that started them.

## Saving and reusing a workflow

To keep a workflow that worked, open the **⋯** menu at the right of the plan's
name in the Tasks tab and choose **Save as workflow…**. Pick a name, which
starts as the plan's, and choose **Save workflow**. The request goes to the
agent through the `/save-workflow` skill. The agent keeps the steps worth
repeating and ends them in a single final step, such as a report. It writes
them generically, leaving out the details that change from run to run, and
saves the workflow with a description that explains input discovery, defaults
and any required inputs or permissions. Missing run targets, credentials or
execution approvals do not prevent authoring; they become run requirements.
You can also ask in chat, "save this as a workflow"; with no name given, the
agent chooses a descriptive one.
Describe a new workflow in chat ("make a workflow that triages flaky tests")
and the agent writes its plan in the journal and saves it without another
confirmation. An explicit request to draft, review or try it before saving
still controls that order. Creating a workflow does not run its steps.
In the workflow page's planning chat, the agent publishes proposals only;
**Save plan** applies them to the workflow that already exists. Each proposal
carries a description for its steps, in the current description's wording
where that still fits. When a proposal changes the description, the page shows
the current and proposed descriptions side by side, and Save plan keeps the
current one unless you choose the proposal's. Either way it records the
proposal, so a declined description isn't offered again. A proposal's
description is offered only if it is newer than where the description came
from: the proposal it was saved from or kept over, or else the workflow's last
change. A description another client saved after the page loaded stays.

Authoring reads the referenced SOPs, runbooks and relevant linked procedures
before proposing execution steps. The plan carries forward their actions,
constraints and useful references; learning the procedure is not saved as work
for every future run. Discovery that depends on changing inputs, such as today's
source revision or failing tests, remains part of execution. An unavailable
source is reported as a planning gap rather than hidden in a future research
step. The execution agent uses current instructions and replans when new
evidence warrants it.

Once you have saved workflows, **Run a workflow** lists them, with a search
field and **New workflow** below them. Pick one, add this run's
details, and choose **Run workflow**: the agent loads the saved workflow with
`sys_workflow_load` and uses its steps as the plan, filling in the details.
For a saved workflow, **Review the plan before work starts** is off by
default; check it to approve the plan first.
The saved steps are a starting point, so the agent can still replan. You can
also ask for a saved workflow by name in chat ("run my flaky-test triage
workflow").

To run a saved workflow on a schedule or a trigger, pick it in New
automation's **Workflow (optional)** field. Each run follows the workflow as
saved, without a plan review. No one is watching the run, so nothing in it
waits for you.
Each run gets its own new session: a schedule can't continue one session, and
a trigger starts a session for each match rather than one task session. A
schedule's session starts as a run of the workflow, with the workflow's saved
steps as its plan, so the workflow's page lists it as soon as it fires. Over the
API, on a server that advertises `scheduled_task_workflow_id` in `/v1/info`,
send the workflow's ID as `workflow_id` and the run's details as
`workflow_details`: the automation stores the workflow, and the server writes the
prompt that runs it, `/workflow Run the saved workflow "<name>" (ID <id>).`
followed by any details after a blank line. A client can still send that prompt
itself, and the automation then stores the workflow it names. Create and update
refuse a workflow its owner can't run. If the workflow is
deleted or no longer shared with the owner, the next run fails with
`workflow_missing` and the automation is paused. On a server that advertises
`session_create_workflow_id` in `/v1/info`, a trigger's session starts as a run
of the workflow too; otherwise the session loads the workflow when it starts work.
The agent first looks up missing inputs, chooses reversible defaults and tries
bounded recovery within your existing authorization. It records its choices
in the journal. Missing input or approval justifies a failure only with the
same concrete evidence required for `needs_input`; uncertainty and the absence
of a person do not justify stopping. Only affected work is blocked, and the
agent continues independent tasks. It passes these constraints to every worker,
including nested workers, so they report blockers instead of waiting for you.

The journal API enforces this using the session's existing server-owned
`omnigent.scheduled_task_origin` and `omnigent.scheduled_task_run` labels.
It follows sub-agent parent links and `omnigent.created_by_session_id` links
for independent workers, including nested workers. No new unattended flag is
needed, and the restriction applies while that automation provenance remains.
An automation's saved source session alone does not identify an unattended run.

Click a workflow on the **Workflows** page to open it: its steps as a graph,
and its runs, newest first. Each run links to its session and shows how many
of its tasks are done, or that it's waiting for you. A run is listed once the
agent writes the saved workflow's steps as its plan, so runs from before this
release don't appear. Hover a step in the graph to see all of it. In a run's
graph, the card says where the task stands, as the strip's does, and a step's
**⋯** menu has its task's action.

A run that started other workflow runs, as in "A workflow can run another
workflow" above, shows **Ran N workflows** under its tasks. The list holds every
workflow run below it, flat, each right after the run that started it. Each
session its session started before its next run adds the workflow run that
session began with, and so on below: each of those sessions adds only the
sessions it started before its own next run. Session start times are in whole
seconds, so a session started in the same second as its starter's next run
counts toward that next run. The list starts open while any of them is working
or waiting, including runs past the first 20, which **Show more** loads. Only
runs of your own workflows link to their workflow or offer actions. A run there that another of them started, and a run on the
called workflow's own page, says **Started by** and links to the session that
started it. A session's Tasks tab shows the same list for its current run when
that run follows a saved workflow, for anyone who can read the session. The
links follow the `omnigent.created_by_session_id` label and session family of
the sessions `sys_session_create` starts on a host or sandbox, so they need the
default `sibling_sessions` feature. Child sessions, and sessions started in
another project, aren't listed.

## Automations

An automation's prompt asks the agent to read its journal first, write a plan if
the session has none, and write a status for each step it worked on before its
final reply. Before each run's prompt, Omnigent labels the session with the run
(`omnigent.scheduled_task_run`), so the entries written during the run carry its
ID. A run of an automation that starts from a session copies the session's
history but not its journal, so the run plans its own work. See
[Automations](AUTOMATIONS.md).

## Tasks

A session's work shows as one list of **tasks**, in two places that always
agree: a one-line preview pinned above the chat ("Tasks 3/7 · Profiling the
request"), and the **Tasks** tab in the session's Workspace rail (a drawer on
phones). Click the preview to open the tab. Both count a failed task as
finished, since its work is over, and say how many failed: a list that ended
with one failure reads "Tasks 9/9 · Finished, 1 failed".

The tasks are the current plan's steps when the session has a plan. Otherwise
they're the agent's own to-do list, which Claude and Codex keep as they work,
so a session shows its tasks without a workflow. Once a session has a plan, the
plan replaces the agent's own list in both places. The agent lists a plan's
steps in the order it works on them.

In the Tasks tab, the plan's name heads the list (the chat preview shows it on
hover), and each task appears once, in order, with its state (not started,
ready, running, stopped, waiting for you, done or failed), its newest
result, and how long it has run while it runs. A done or failed task shows when
it finished, stamped the way chat messages are ("8:56 PM" today, "Nov 11,
8:56 PM" earlier). A started task is running while the session's turn, a
background task it left running or a sub-agent is still going, and stopped once
nothing is. A ready task's **⋯** menu has **Run**, and a stopped task's has
**Continue**: each sends the agent a message asking it to do that, then go on
with the rest of the plan. A task waiting for you has **Continue** too, which
tells the agent it's fine to go ahead with that task, marking it started (or
done, if its work is already done), then the rest of the plan. While the agent
waits on a question it asked about that task, it can't read a message, so
Continue takes you to the question in the chat instead; on a workflow's or an
automation's page, it opens the run's session at the question. A failed task's
menu has **Retry**, which asks the agent to run it again, then go on with the
rest of the plan. A task that waits on a failed task, directly or through tasks
that haven't started, says **Can't start** and names the failed task until it
runs again, here and in a run's graph; when only those tasks are left, the chat
preview names the failure
("Failed: Run the tests"). While the agent works, a running task's menu has
**Stop**, which asks the main agent to stop the workflow's background tasks,
subagents and other Omnigent sessions. Each worker is told to stop its own
tasks, agents and sessions recursively. The main agent verifies the stop,
preserves results and records what remains; it reports anything it could not
stop. This is a message requesting coordinated cleanup; the composer's Stop
still interrupts the current turn. A task waits for you while a question or
permission prompt in the chat waits for your answer. Its history marks a restart after the task was done
or failed. Tasks waiting for you are pink, and an idle list
with tasks the agent could still run says "Stopped" ("Run ended" after an
automation run), so it never looks about to run. Then a play button at the top,
beside "Updated …", asks the agent to continue the plan from where it left off.
Continue, Run and Retry also ask it to resume or restart needed background
tasks, agents and Omnigent sessions recursively, checking their state to avoid
duplicating live or completed work. The header's Stop remains available while
background tasks or child agents run after the main turn ends. Once pressed, it
shows a disabled **Stopping…** until the session stops working, then the play
button. A stop message that doesn't go through brings Stop back, and so does
another message the session takes, such as Continue. A run's row on a
workflow's or an automation's page has the same buttons, and its strip and its
graph the same task menus, which message the run's session. A summary line and a strip
count the tasks in each state, and stay at the top as you scroll: hover a
segment of the strip for a card with that task's status and its **⋯** menu, or
click it to jump to the task. In
a plan, the strip links two neighboring tasks when one waits on the other, so a
gap between them means they can run at the same time; hovering a task's segment
arcs it to the tasks it waits on and the tasks that wait on it. To see a plan's
parallel branches, the graph button beside "Updated …" opens the plan's graph
full screen, as a run's row does, with each task's state and **⋯** menu. When the agent replans, the new
tasks simply appear. A task's chevron opens what it waits on, its goal and its
history: each status, oldest first. Tasks from the agent's own list show only
their name and state.

### Tasks in the chat

The chat marks where each task starts and ends, in the same form as a
sub-agent's start and end: "Started", "Completed", "Failed" or "Waiting for
you on", then the task's name. Each plan the agent writes adds one
line too, such as "Made a plan: Cut GET /orders p95 by 20% · 5 tasks" or
"Updated the plan: added Pre-warm the pool, removed Overlap the check". Tasks
from the agent's own list get Started and Completed.

The two link to each other. Clicking a marker's task opens the Tasks tab
scrolled to it, and clicking the plan line opens the tab. Clicking a task in
the tab scrolls the chat to its newest start while it runs, or to where it
ended, loading older history if needed; a task that hasn't started has no
marker yet. A task the agent drops from its plan leaves the tab, and its
markers stay in the chat but no longer link; hovering one says so.

The server writes the markers into the transcript (`resource_event` items
whose `event_type` is `session.journal.task` or `session.journal.plan`) when
the journal accepts a status or a plan, or when the agent's own list changes.
A retried write adds no second marker, and sessions from before markers have
none.

A marker stands in for the journal write behind it, so the chat shows no tool
row for a `sys_journal_write_status` or `sys_journal_write_plan` call the
journal accepted, or one still running. A rejected write gets no marker, so its
row stays and shows the error. Reads and notes show as tool calls.

When the agent writes the session's first plan while you're watching, the
Tasks tab opens beside the chat; on phones the drawer stays closed so the chat
stays in view.

The tab doesn't show the agent's notes; they're for the agent, which reads them
back with `sys_journal_read`. With no tasks yet, the tab links to starting a
workflow, the same as **Run a workflow** in the composer's **+** menu. On
servers that don't keep journals, the tab appears once the agent makes a to-do
list.

New entries arrive live over the session's event stream. After a reconnect the
tab fetches whatever it missed, and while the stream is down it checks every
30 seconds.

## API

| Method | Path                       | Notes                                                                                                                                                                                                           |
| ------ | -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`  | `/v1/sessions/{id}/journal` | Read access. `limit` (1–1000), `order` (`asc` or `desc`), `after` and `before` (entry IDs, as for conversation items), `kind`, `step`. Returns a list page. `kind=plan&order=desc&limit=1` is the current plan. |
| `POST` | `/v1/sessions/{id}/journal` | Written by the session's runner for its agent's tools; the call must carry `X-Omnigent-Orchestration-Source` naming the session.                                                                                |

`POST /v1/sessions/{id}/journal/input-requests` asks the user for
`sys_workflow_request_input`; like the append, only the session's runner calls
it. A retry with the same idempotency key reuses the status and the question.

Each new entry is also published as `session.journal.appended` on
`GET /v1/sessions/{id}/stream`. `GET /v1/info` reports `session_journal: true` on
servers that keep journals.

## Saved workflows

A saved workflow is a named plan its owner can run, private to that owner unless
they share it (see below), with steps in the plan's step format. Running one will copy its steps into the
session's journal as the plan, and the entries written under it carry its ID in
`workflow_id`. Saving a session's plan as a workflow names it the same way, so
the Tasks tab marks the plan with a Workflow chip either way. Saving uses
`start_run: false` on the journal append and preserves completed steps and their
dependencies; invoking the workflow again starts fresh. Workflows have no
versions: an edit rewrites the workflow, and each run's journal keeps the plan
it ran.

- `GET /v1/workflows`: the caller's workflows by name, without their steps.
  `limit` (1–200, default 50), `after` (the previous page's `next_cursor`) and
  `name` (an exact name). The cursor retains the page's name boundary if its
  last workflow is renamed or deleted. Older clients can still use `last_id`.
- `POST /v1/workflows`: `name` (one line of at most 80 characters, unique among
  the caller's workflows; 409 otherwise), `description` (at most 2,000
  characters and 2,000 stored bytes, including compression/encryption framing)
  and `steps`. Text within the character limit can exceed the stored-byte limit;
  the server rejects it without saving and reports the stored size and limit.
- `GET /v1/workflows/{id}`: one workflow, with its steps. Another user's
  workflow is 404 unless it is shared with the caller. `viewer_role` is `owner`
  or `viewer`, and a viewer also gets `owner_display_name`.
- `GET /v1/workflows/shared`: the workflows other people shared with the caller,
  ordered by ID; `limit` (1–100, default 50) and `after` (the previous page's
  `next_cursor`). A page can be short, even empty, while `next_cursor` is set.
- `PATCH /v1/workflows/{id}`: any of `name`, `description` and `steps`; fields
  left out keep their values. With `expected_description`, the new description
  applies only while the stored one is still that text. `description_source`
  names the planning-chat proposal the description was saved from or kept
  over; the workflow returns it until the description is written without one or
  another planning chat is attached.
- `DELETE /v1/workflows/{id}`: deletes it, then who it was shared with.

### Sharing a workflow

The owner shares a workflow through `/v1/workflows/{id}/permissions`, like an
automation: `GET` lists the grants, `PUT` with `user_id` and `level` adds one,
and `DELETE /v1/workflows/{id}/permissions/{user_id}` removes one. Grants are
Read only and never public, and only the owner may call these routes; agents
may not. People a workflow is shared with, directly or through a group, can
view it, run it and copy it, but only its owner can change, share or delete it.
A run is the runner's own session, so runs stay private: the runs list shows
each caller the runs in sessions they can read. An agent can load a shared
workflow by ID, so a run of one can read its description; lookups by name and
`sys_workflow_list` keep to the caller's own workflows. Each workflow reports
`shareable: false` when the server can't keep its grants, such as one saved
before sharing was available, and `GET /v1/info` reports `workflow_sharing:
true` on servers that share workflows. The server's sharing mode applies: with
sharing off, nothing new can be shared.

Workflows live in `workflows`, keyed by workspace and ID, with encoded JSON
steps of at most 16,383 bytes stored. A unique index enforces names per workspace
and owner; single-user mode stores the reserved `local` owner. Names follow the
database's collation: case-insensitive on MySQL, case-sensitive on SQLite and
PostgreSQL. `GET /v1/info` reports `workflows: true` on servers that store them.

Deleting an account removes its saved workflows, the grants on them and the
workflow grants it held, in bounded batches. Reusing a deleted username waits
for any interrupted cleanup to finish, so a new account cannot inherit the old
workflows or grants. Rotating credentials preserves workflows.

## Usage telemetry

Workflow events use the same server-side structured debug-log sink as automation
events (`omnigent.server.scheduled.telemetry`). Configure that sink as for the
rest of the server; there is no separate analytics client or database migration.
UI, API and agent tools all reach these server write boundaries. Delivery is
best effort and logging failures never fail an accepted write.

| Event | Emitted after | Counting key |
| --- | --- | --- |
| `workflow_created` | A workflow is persisted, including an empty draft. | Workspace + `workflow_id` |
| `workflow_saved` | A nonempty plan is saved by POST or PATCH. Edits and retries can emit another save. | Workspace + `workflow_id`; use the first observed save for adoption. |
| `workflow_plan_written` | A new plan version is appended to a session journal. | Workspace + `session_id` + `journal_entry_id` |
| `workflow_step_status_written` | A status for a step in the current plan is appended. | Workspace + `session_id` + `journal_entry_id` |

The log envelope carries `user_id`, `session_id`, `workspace_id`, `client_time`
and the request ID. Creation and save events carry `step_count`, `has_plan`,
`workflow_created_at` and `creation_source` (`agent` for an agent's write,
otherwise `api`, including the web UI). Metadata edits and planning-session
attachments do not emit saves. Rejected writes emit no successful-write event;
their HTTP audit events retain the failure status and error classification.

Journal events carry these dimensions:

| Attribute | Meaning |
| --- | --- |
| `execution_source` | `automation`, `interactive`, or `unknown`. Both spawning parents and independent workers' creators are followed. Missing ancestry, cycles or failed metadata reads are unknown unless an automation ancestor was found. |
| `workflow_kind` | `saved` when the plan names a workflow; otherwise `ad_hoc`. This is the association at the time of the event. |
| `workflow_id` | The saved workflow ID, absent for ad hoc plans. |
| `plan_id`, `plan_version`, `plan_created_at` | The persisted plan version the entry belongs to. A plan ID is the same ID returned on the saved workflow's runs page. |
| `journal_entry_id`, `journal_position`, `entry_created_at` | Persisted identity and order; timestamps are epoch seconds. Retried appends emit no second event. |
| `step_count` | Number of steps in that plan version. |
| `root_session_id`, `parent_session_id`, `created_by_session_id` | Links to session metadata and usage events, including subagents and independent workers. |
| `automation_session_id`, `task_id` | The observed automation ancestor and task, when available. |
| `scheduled_task_run_id` | The occurrence recorded on this journal entry. Join it to automation events' `run_id`. It is deliberately absent when only an ancestor's current occurrence is known. |

Plan events additionally carry `previous_plan_id`, `plan_change`, `step_keys`
and `previous_step_keys` (JSON arrays). `plan_change` is `made`, `replaced`, `updated`,
`renamed`, `association_changed`, or `unchanged`. Status events carry `step_key`,
the zero-based `step_index`, `status` (`started`, `done`, `failed`, `needs_input`),
and `plan_elapsed_seconds`. Each step key contains only the persisted plan ID
and zero-based step index. For each current step, `previous_step_keys` gives its
key in the preceding plan, or null for a new step; this preserves lineage across
reordering and replans without encoding authored step IDs. Names, step IDs,
goals, descriptions, prompts, notes and status text are not included.

### Dashboard definitions

Build daily, rolling-seven-day and whole-window results from deduplicated
events. Recompute distinct users and sessions over the entire period, rather
than adding daily distinct counts. Use UTC windows and mark the current day
partial when it is included.

| Metric | Evidence |
| --- | --- |
| Workflows created / creators | Distinct workflow IDs / users from `workflow_created`; split drafts with `has_plan`. |
| Saved workflows / savers | First `workflow_saved` per workflow. Keep the first-save history outside the reporting window so edits do not count as new adoption. |
| Workflow users / sessions | Distinct users / sessions with step-status events, grouped by `execution_source` and `workflow_kind`. |
| Plans with execution activity | Distinct `plan_id` values with step-status events. Keep plan publication and plan-only editor proposals separate. |
| Step outcomes / failures / waiting | Latest status per session and step lineage at the cutoff, ordered by journal position. Follow `previous_step_keys` across replans. `failed` and `needs_input` are distinct outcomes. |
| Time to first step | First `started` event for a plan minus its `plan_created_at`; report sample count with percentiles. |
| Plan progress | Join a plan's `step_keys` to those steps' latest statuses at the cutoff, following `previous_step_keys` for progress retained across replans. All current steps must be `done` to infer completion. Missing statuses are pending/unknown. |
| Automation delivery, startup errors and latency | Existing `scheduled_run_*` events, joined by occurrence ID. Startup success is prompt delivery, not workflow completion. |

A plan version is not necessarily a new logical invocation: agents can replan,
and saving an ad hoc plan writes another version with the saved workflow's ID.
Use `previous_plan_id` and `plan_change` to inspect those revisions; do not call
every plan write a new execution. Session adoption counts avoid that ambiguity.
Saving afterward does not reclassify earlier ad hoc status events. A session can
participate in multiple cohorts, so their distinct-session totals are not additive.

Automation provenance describes the session's origin, including later human
follow-ups to an automated session. Workflow classification starts with journal
evidence: a trigger that fails before a plan is written has unknown workflow
kind. Retain those failures and an attribution-coverage count in scheduler
reports; dropping them would bias the success rate. Deleted ancestors and events
outside log retention also remain unknown. There is no historical backfill.

### Tokens and cost

Join workflow session IDs to existing `session_created` / `session_metadata`
lineage and usage events. Follow both parent and creator links to include work
delegated by the workflow. Preserve unknown ancestry and missing usage as
coverage gaps.

- `response.completed` usage has `usage_kind=delta`, `usage_scope=response`;
  deduplicate by response identity before summing within a time window.
- `session.usage` has `usage_kind=cumulative`, `usage_scope=session_subtree`.
  Use the latest snapshot at the cutoff, and only one root per spawn tree.
  Do not add repeated snapshots or both a parent and its children's totals.
  Independent workers have separate spawn trees and must be included separately.
- A session can do work before, between and after workflows. Whole-session
  totals measure workflow-associated session spend, not exact per-workflow
  spend. For a bounded interval, use response deltas or complete before/after
  snapshots and report missing baselines. Never substitute zero for missing
  token or cost evidence, or sum overlapping cohorts as though disjoint.

## Storage

Entries live in `session_journal_entries`, beside the session metadata, keyed by
workspace, session, position and creation time; `session_journal_heads` holds
each session's next position. An append locks only its session's heads row, so
one session's appends run in order without slowing other sessions or the
session's own metadata updates. An entry's `content` is compressed JSON, at
most 16,383 bytes stored.
