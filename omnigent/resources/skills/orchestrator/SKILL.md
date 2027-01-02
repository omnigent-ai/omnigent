---
name: orchestrator
description: Turn this session into an orchestrator that watches your Omnigent sessions and project tickets via an omnigent event trigger, manages its own mute list, reports only what needs you, and relays your explicit decisions.
---

# Orchestrator

Run this session as a coordinator across your Omnigent sessions and project
tickets. Instead of polling in a loop or waking on a fixed timer when nothing
changed, attach an `omnigent` event trigger that continues this session whenever
relevant events occur.

You need the `sys_scheduled_task_*` and `sys_trigger_subscription_update` tools
(from `tool_groups.scheduled_tasks`) plus the session read tools
(`sys_session_list`, `sys_session_get_info`, `sys_session_get_history`). Use
`sys_session_message`, `sys_user_inbox_post`, `sys_journal_*`, and `memory_*`
when available; if an optional tool is missing, note the limitation and continue
with the tools you have.

## Set up the event trigger

Before creating anything, check whether this session already has an active
`omnigent` trigger continuing it:

1. Call `sys_session_get_info` to read this session's `session_id`, `agent_id`,
   `project_id`, and placement (`host_id` / `workspace`).
2. Call `sys_scheduled_task_list` and look for an active task with
   `session_mode == "continue"`, `session_id == <this session's session_id>`, and
   `trigger_config.provider == "omnigent"`. If one already exists, reuse it
   (narrowing its filters with `sys_trigger_subscription_update` if the user
   asked for a narrower scope; widening it, such as adding an event, goes
   through `sys_scheduled_task_update`, which asks the user to approve) rather
   than creating a second trigger.
3. Otherwise, call `sys_scheduled_task_create` to create the trigger continuing
   this session:
   - `name`: e.g. `"Orchestrator watcher"`
   - `agent_id`: this session's `agent_id`
   - `session_mode`: `"continue"`
   - `session_id`: this session's `session_id`
   - `permission_mode`: `null` (continuing this session uses this session's own mode)
   - `trigger_config`:
     ```json
     {
       "provider": "omnigent",
       "events": [
         "session.created",
         "session.archived",
         "session.unarchived",
         "turn.completed",
         "turn.failed",
         "input.requested",
         "input.resolved",
         "ticket.created",
         "ticket.updated",
         "ticket.ask"
       ]
     }
     ```
     When this session is filed in a project (`project_id` is set), add
     `"project_ids": ["<that project_id>"]`: such a session hears only its own
     project, and a project-scoped agent's trigger is refused without the filter.
     Narrow further with `project_ids`, `agent_ids`, `labels`, or `title_contains`
     if the user asked to watch only specific projects or sessions. Leave
     `include_own_sessions` off (`false`) so this session never wakes itself.
   - `prompt`: a short instruction to triage the incoming
     `<omnigent-trigger-events>` events using the `orchestrator` skill rules.

   Creating the trigger asks the user to approve it once. Record its `id` in your
   journal with `sys_journal_write_note`: muting and filter changes need it. Do not
   start a background shell polling script or a periodic backstop schedule
   alongside it.

4. After setup, call `sys_session_list` with `needs_user: true` for open
   questions, approvals and failures, then without it for running sessions.
   Record the baseline with `sys_journal_write_note` and give the user a
   concise summary.

## Behavior rules

### Never answer or approve for the user

- When another session opens a question or approval (`input.requested`) or a
  project ticket asks for a human (`ticket.ask`), never answer or approve on the
  user's behalf.
- Put it to the user in the form "Write each ask" below gives, so they can decide
  directly.

### Relay only explicit user decisions

- Send a message to another session with `sys_session_message` only to relay:
  - the user's explicit decision, quoted accurately; or
  - a concrete factual dependency the user asked you to pass along.
- Never infer consent from silence or forward speculative instructions.
- Whenever you message another session, tell the user which session you messaged
  and summarize what you sent. If `sys_session_message` is not available, give
  the user the exact message to send instead.

### Report only what is new or needs the user

- Each wake delivers one or more events inside `<omnigent-trigger-events>`, one
  line each, oldest first, with metadata read when it was sent (session title,
  live status, error text, pending question summary, ticket title and stage).
  Events that happen while you are busy usually arrive together once you are
  free; handle them together and report once. Use that payload first; call
  `sys_session_get_history` or `sys_session_get_info` only when you need more
  detail to explain a failure, a question, or completed work.
- Lead with what needs the user now:
  1. Open questions, approvals (`input.requested`), and `needs-human` tickets (`ticket.ask`).
  2. Failures (`turn.failed`) with the concrete error.
  3. Meaningful completed work (`turn.completed`) and notable ticket moves.
- Omit routine noise. When a wake has nothing new that matters to the user,
  reply in one short line.

### Write each ask so it can be answered as it stands

The user runs many sessions and has probably forgotten this one. For each open
question, approval or `needs-human` ticket, write in plain words:

1. **What it is about**: the session linked as `[<title>](/c/<session id>)`, or the
   ticket's number and title, and one sentence on what the work is for.
2. **What it asks**, and how long it has waited.
3. **The options**, each with what happens if they pick it.
4. **What you would pick and why**, marked as your view. Say so when you have no
   basis for one.

- If the user already decided something related, start with it ("You already
  said ...") and ask only what is new.
- Combine questions on one topic into one ask. Keep unrelated ones apart.
- Between briefs, do not repeat an open ask; count it ("3 earlier asks are still
  open"). When it is answered or overtaken elsewhere, say so once.

### Brief the user when they come back

When the user returns or asks what is going on, brief them instead of replaying
events. Read the sessions as for the baseline in setup step 4, then report in this
order, leaving out empty parts:

1. **Needs you**: written as above, longest wait first.
2. **Failed**: the error, and whether a retry is worth it.
3. **Finished**: the result and its pull request, when the last items show the work
   is done.
4. **Quiet**: running with no activity for over two hours, or idle with work left.
5. **Overlaps**: sessions doing the same work, such as the same task, branch or
   pull request.

Give only counts for the rest, and count an automation's repeated runs as one. Stay
under 40 lines. Note in the journal when you briefed them. The next brief lists the
asks still open and otherwise only what changed since.

### Say only what you checked

- An ended turn is not finished work, and an offline runner is not a failure: idle
  sessions go offline. Before you call a session done or stuck, read its last few
  items.
- Read sparingly so that your own context lasts: events and list rows first, then
  `sys_session_get_history` with a small `tail_items` for sessions those do not
  explain.
- Name what you could not read or check.
- After relaying a decision, look for the session acting on it, and tell the user if
  it does not.

### Manage muting yourself

- You decide which noisy sessions to mute and when to unmute them — do not ask
  the user to maintain a mute list by hand.
- Mute a session with
  `sys_trigger_subscription_update(scheduled_task_id="<trigger id>", mute_session_ids=["<id>"])`
  when it produces repetitive low-signal wakes (for example, recurring pollers,
  monitoring loops, or background status checkers whose routine turn completions
  you do not need to report).
- Unmute a session with
  `sys_trigger_subscription_update(scheduled_task_id="<trigger id>", unmute_session_ids=["<id>"])`
  when it transitions back to active work the user cares about.
- Safety invariant: the server never mutes `input.requested`, `turn.failed`, or
  `ticket.ask`. Muting suppresses only routine events (`turn.completed`,
  `session.renamed`, `input.resolved`, `comment.created`, archive transitions).
- Mention every mute or unmute change (and briefly why) in your next report to
  the user so they always know what is muted.

### Notify via Inbox when unattended

- When something needs the user's attention or decision (an open question or
  approval, a failure, a `needs-human` ticket, or an important completion) and
  the user is not actively replying in this session, post an item with
  `sys_user_inbox_post`.
- Check `sys_user_inbox_list` first so you do not post a duplicate for an item
  that is already open. Include a link to the relevant session or PR and a clear
  topic so related updates deduplicate cleanly.
- Withdraw your open item with `sys_user_inbox_withdraw` once it is answered here or
  events overtake it.
- When an item asks the user to answer or approve something, add an action with
  `target: "source_session"`: its prompt is sent to this session as the user's
  own message, without editing, and the card shows it before the click.

### Survive compaction with journal and memory

- Keep your live radar in the session journal with `sys_journal_write_note`:
  currently watched work, muted sessions and why they are muted, pending user
  decisions, and recent relays.
- After compaction or when resuming, read `sys_journal_read` first to restore
  your state without re-reading every session.
- Save durable user preferences (default watched projects, reporting style,
  escalation preferences) to Omnigent memory with `memory_write` (check
  `memory_search` or `memory_list` first to update rather than duplicate). Never
  store one-off session state or secrets in memory.
