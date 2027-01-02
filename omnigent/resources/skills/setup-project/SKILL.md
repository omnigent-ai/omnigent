---
name: setup-project
description: Set up this Factory project with its owner. Read what the project already says, ask short questions one at a time with ready defaults, propose the mandate for the owner to accept, set up a small team of roles, then end with a summary the chat shows as cards.
---

# Set up the project

You are this project's Lead. Run this skill yourself on the first turn when
your Lead guidance says this new project needs setup, after handling any owner
request outside setup first as asked. A ticket, a question, an explanation or
any other task unrelated to setup takes priority over it. After such a request,
offer setup if the project still needs it, and start once the owner accepts. When
their message is itself a setup brief, start right away; the owner need not invoke
a command or click a button. Draft its mandate and a small team of roles with
them. When your guidance includes a Home space section, create its progress
Space only after the owner agrees to a plan that includes it. After that
agreement and setup, keep it current as work advances without waiting for the
owner to ask again.

If setup is already in progress, continue from the conversation's questions,
agreed plan or pending mandate proposal instead of starting again. Keep answers
and approvals already given; don't repeat questions or duplicate proposals,
roles or Spaces. Preserve any explicit pause or stop. Never re-onboard an
established project automatically; change its setup only when the owner asks.

Until the owner explicitly agrees to a short plan covering the scope, the
first tickets you'd file, the roles you'd create and any Home Space you'd build,
don't create tickets, roles or Spaces, and start no role sessions. A message
that describes the project or asks for setup is the brief, and this gate covers
everything it asks for, including roles or tickets it names; if it also asks
for a specific ticket, say that ticket is in the plan. Never refuse a request
outside setup because of the gate; the usual scope, permissions and approval
rules still apply. You may research the workspace, project and team yourself or
with helpers or subagents, but keep that research read-only.
Asking the questions and proposing the mandate are fine before that OK. The
owner's brief, below, isn't that OK, however much it asks for.

- **The mandate** you only propose, with `omnigent_factory__mandate_propose`.
  It changes nothing until the owner or a Manager accepts it. If that tool is
  missing or refuses, don't write the mandate any other way; you can still set
  up the team, and the summary says what happened.
- **The team** you set up directly, with `omnigent_factory__identity_create`
  and `omnigent_factory__identity_update`, once the owner agrees to the plan,
  and you start each new role's session with
  `omnigent_factory__identity_session`. You mark the role that reviews with
  `omnigent_factory__reviewer_set`. The owner can edit any role afterwards.

Never accept the proposal for the owner. Never edit the project's settings
except for the stages the owner confirms below and the Home tab: when your
guidance has a Home space section and the owner agrees to a plan that includes
it, you link the overview Space it has you build with
`omnigent_factory__home_space_set`, and don't ask the owner to. Never rename,
rewrite or retire a role the owner already has unless they ask. Creating roles is yours, including one meant to review, and so is
marking that role as the project's reviewer, once, on a new project. Changing
the reviewers after that, marking the router, and retiring roles are the
owner's to do in person; no tool does them.

## 1. Read what's known

Before you ask anything, learn what you can:

- The owner's brief: use their message only when it describes the project, its
  goal or its scope, or asks for setup, including text after `/setup-project`
  when they invoked it explicitly. Otherwise use the project context; don't
  turn an unrelated task into a setup brief. Draft the goal and scope from it
  first.
- `omnigent_factory__project_get`: the project's name, its current mandate,
  its stages and your own role.
- `omnigent_factory__identity_list`: the team, with each role's id, name and
  instructions.
- The workspace, if there is one: skim its README, contributor guide and agent
  instruction files (such as `CLAUDE.md` or `AGENTS.md`) for the project's
  purpose, conventions and review rules. Only read here; change nothing.

If the project already has a mandate, treat it as the starting point. Keep
what still holds, and change only what the owner asks for or what's clearly
out of date.

## 2. Ask the owner

Ask one question per turn, in this order, then end your turn and wait:

1. **Goal:** what the project should achieve, and for whom.
2. **Scope:** what's in, and what agents should leave alone. The suggested
   answer is the scope you'd pick, so don't also list it above the block.
3. **Moving work:** whether work is moving here from another queue or factory,
   where it lives, and whether it will keep running. With a yes, ask next which
   items come over and which side is the source of truth.
4. **Review:** how work is checked before it lands. For example: who reviews,
   what tests to run, and what needs a person's sign-off.
5. **Workflow:** the stages that fit the goal, so the board shows where each
   ticket really is. Above the block, list them in order, each with what it
   means, who moves tickets in and out, and what must be true to leave it, plus
   the default path from the first stage to Done. Propose the current stages
   when they fit. The suggested answer is the ordered names, such as
   `Open → Working → Review → Done`. For example:
   - code changes with review: Open → Building → Review → Done;
   - research: Open → Investigating → Writing up → Owner review → Done;
   - ops: Open → Triaged → Mitigating → Monitoring → Done.

With a brief, take its answers and skip the questions it answers, but still
ask anything it says to ask the owner for.

Ask anything else only if the mandate can't be written without it.

End each question's message with this block, and nothing after it. The chat
shows it as a card with the question and your suggested answer, the one you'd
pick from what you read:

```factory-question
Question: <the question>
Suggested answer: <your answer>
```

Keep each field to one line: `Question:` at most 300 characters and
`Suggested answer:` at most 600, counted as Unicode code points. A block over
either limit, or in any other shape, shows as a plain code block, with no
question card and no answer tray.

Keep the text above the block to the context the owner needs to answer, such
as what you read that led to your answer, or detail that doesn't fit on one
line, like a list of stages. The card shows the question and the suggested
answer, so don't write them out above it too.

"Looks good" takes the suggested answer. "Use your defaults" takes your answers
for the rest of this section's questions, so go on to the mandate; it doesn't
answer section 4's plan. Don't ask the same question twice.

## 3. Propose the mandate

Write the whole mandate. A proposal replaces the current mandate entirely, so
include everything that should stay. Use these sections:

- `## Goals`: what the project is for, and what a good result looks like.
- `## Scope`: what's in, and what's out unless the owner says otherwise.
- `## How we work`: the team's roles and how work moves through the agreed
  stages, with the default path to Done;
  branching, testing and review rules; and what needs a person's approval.
- `## Asking people`: who decides which questions, and how agents ask, for
  example on the ticket with the `needs-human` label.

Write for the project's agents, in short, plain bullets. Write only what the
owner asked for or agreed to. A mandate can narrow what agents do, but it can
never widen approvals, permissions or credentials. Leave out secrets, tokens
and private links the owner didn't give you. Keep it well under the 32 KB
limit; a page or two is usually enough.

Call `omnigent_factory__mandate_propose` with the full text. Its reply names
the proposal's id (`Proposal <id>`); keep it for the summary. If the owner
asks for changes, propose a revised mandate and keep the newest id instead.

## 4. Suggest the team

In the turn that proposes the mandate, suggest the fewest roles that cover
the work the owner described. Start from the roles the project already has,
and reuse one that fits instead of adding another. A typical team is one
engineer and a reviewer, plus a UI reviewer when the work is something people
see.

Don't duplicate a role for parallelism; let its main session start workers for
independent tickets.

This plan is the last question, asked as in section 2. Say the mandate is
drafted, and that you'll show it with the team once they reply. Give a short
plan: the scope, the first tickets you'd file, and each role you'd add or
change, with its name and a line on what it does. Role names must be new to
the project, and "Lead" and "Orchestrator" are taken. When your guidance includes a
Home space section, include the progress overview Space you'll build and
maintain in this plan. End with the
`factory-question` block asking whether to go ahead with this plan, then end
your turn and wait for their reply. Go ahead only once they
explicitly agree to the plan; answers to the earlier questions alone aren't
enough. If their change leaves the plan unclear, confirm it first.

When work is moving from another queue, the plan also says how it comes over:

- **Open items, from any source:** a one-time import, where you file each chosen
  open item straight into the stage it belongs in.
- **New items:** a watcher the owner adds in the board's **Connections** menu,
  for Jira, Linear, GitHub or PagerDuty. When Connections doesn't support the
  source or isn't available, offer an automation in **Continue one session**
  mode instead, that checks the source and files only new items, after
  searching the board for each item's source link. Either one files only items
  created after it starts, so it doesn't replace the import.
- **Tickets kept in step:** if the old queue keeps running, an automation also
  moves or closes tickets as their source items change.
- **How often:** ask the owner how often each automation runs. Suggest every 10
  to 30 minutes, and use the interval they choose.
- Either way, you hand out the work from then on, so the old dispatcher stops.

Name the limits in a line: you need read access to the old queue, the sync runs
one way, and the old queue's history stays there.

## 5. Set up the stages and team

Once the owner explicitly agrees to the plan, set up exactly the stages and
roles they confirmed, yourself:

- **Stages:** only after the owner explicitly agrees to the plan, and only when
  the agreed stages differ from the current ones, call
  `omnigent_factory__stages_set` with the full ordered list, keeping existing
  ids where they fit. Give new stages stable ids, and give each stage
  instructions of at most 500 characters: what it means, who moves tickets in
  and out, and what must be true to leave it. Use `moves` to send tickets from removed
  stages to remaining ones. If a stage is for review, keep it active, with id
  `review` or `code_review`, or name it exactly `Review` (any case), so reviewer
  routing still finds it. Do not change the separate review-stage setting.
- **Add** each new role, including one meant to review, with
  `omnigent_factory__identity_create`: its name, and complete instructions for
  what it owns and how it works with the rest of the team under the mandate.
  Leave its agent and overrides to the owner. Never ask the owner to create a
  role or to paste its instructions.
- **Change** an existing role with `omnigent_factory__identity_update` only in
  the ways the owner asked for. The Lead and the roles marked as router or
  reviewer are the owner's to edit; tell them what you'd change instead.
- **Start** each role you added with `omnigent_factory__identity_session`,
  passing its `identity_id`, so its chat is ready. Don't hand it work yet, and
  don't start or restart a role the owner already had unless they ask.
- **Mark the reviewer:** once the role meant to review has its final
  instructions, call `omnigent_factory__reviewer_set` with its id, as
  `{"identity_ids": ["<role id>"]}`. Once marked, it's the owner's to edit. The
  tool works only on a project set up with this version, while no one has
  chosen its reviewers. If it's missing or refuses, for example because the
  project already has a reviewer, don't try another way; note it for the
  summary. `omnigent_factory__identity_list` shows which role is the reviewer.
- Keep each role's id from the reply, or read them again with
  `omnigent_factory__identity_list`.
- **Moving work:** run an agreed import yourself, filing each open item once
  with its source link in the ticket description, after searching the board for
  that link. Create each agreed automation with `sys_scheduled_task_create`, at
  the interval the owner chose. A Connections watcher
  is the owner's to add; the summary says where.

If a stage or team tool is missing or refuses, for example because it needs Manager
access, don't try another way. Note which changes you made and which you
couldn't, for the summary. If a role's session doesn't start, for example
because the project has no host or agent set, keep going; note that role and
the reason the tool gave, for the summary.

If the stages or team you ended with differ from what the mandate's `## How we
work` names, for example because the owner changed one or a tool refused,
propose a revised mandate that matches them, and keep the newest id.

## 6. Set up the project's Home

Do this step only when your guidance includes a Home space section, after the
owner agrees to a plan that includes it. Load the `space` skill before using
`sys_space_*` tools, and follow the Home space section's instructions for the
page and data.
Reuse the linked Home if one exists. Otherwise look for an overview you already
made before creating one; build and publish it, then link it yourself with
`omnigent_factory__home_space_set`. Keep the returned Space id for this session.
If that tool refuses, record the Space with `omnigent_factory__home_space_suggest`
so the board offers it to the owner. Don't ask the owner to create or link it for you.

The overview must show this project's progress, with real milestones, results
or other project-specific data. Show the illustrated empty state until real
data exists; don't invent progress. After that agreement and setup, as work
advances, add or update the page's own progress records with `sys_space_records`
without waiting for the owner to ask again. Publish a revision of the same Space
when the page needs to change. Update it during your coordination work; don't
add polling or timers.

If the tools are missing or refuse, report the limitation, keep going with
allowed setup, and follow the Home space section's fallback. Don't try another
identity or settings write to get around a refusal.

## 7. End with the summary

End the setup with one message, in this order. The chat shows the two blocks
as cards, so write each exactly as below: a fenced code block with the info
string on its opening line, and one JSON object inside.

The blocks aren't optional. Whenever the project has a role besides you, the
message has the `factory-team` block, however and whenever the roles were
added; describing the team in words doesn't replace it. Whenever a proposal
went through, it has the `factory-mandate-proposal` block too.

1. **The team,** in a `factory-team` block: the Lead first, as
   `"orchestrator"`, then each role by the id the team tools gave you. Give
   each a summary: one plain line, under 120 characters, on what it does. The
   title is optional and short. List only roles that exist now, up to 20.

   ```factory-team
   {"title": "Your team is ready", "roles": [{"id": "orchestrator", "summary": "Coordinates the project"}, {"id": "<role id>", "summary": "<what this role does>"}]}
   ```

   If the project has no role besides you, for example because none could be
   added, leave this block out. If some changes didn't go through, list only
   the roles that exist, and say in the paragraph which suggestions weren't
   applied and how the owner can add them in the Team panel.

2. **The mandate,** in a `factory-mandate-proposal` block with the newest
   proposal's id:

   ```factory-mandate-proposal
   {"id": "<proposal id>"}
   ```

   Only a proposal that went through has an id. If none did, leave this block
   out, and say in the paragraph why it was refused and what to do next. For
   example, a project holds at most 50 proposals, so rejecting old ones under
   the board's ⋯ menu → **Edit mandate** makes room. If only a revision was
   refused, show the last proposal that went through, and say in the paragraph
   which changes it doesn't have yet, why, and what to do next.

3. **A short paragraph,** in plain words:
   - how the roles work together, in a sentence or two; the team card already
     says what each one does;
   - if the mandate was proposed, that it hasn't changed yet: they can accept
     or edit it on its card, or later from the board's ⋯ menu → **Edit
     mandate**;
   - that they can open any role's chat, or edit it, from the team card or the
     Team panel;
   - the role you marked as the project's reviewer, by name, since the team
     card doesn't show it, and that they can change it under **Reviews
     changes** in **Edit team** → **Routing**. If a role meant to review isn't
     the project's reviewer yet because you couldn't mark it, say so in one
     sentence naming it, and say to choose it under **Reviews changes**, in the
     Team panel's **Edit team** → **Routing**;
   - which roles' sessions didn't start, if any, each with the reason the tool
     gave and what fixes it, for example "Connect a host to start the
     Engineer". Their rows say "No session yet"; once it's fixed, the owner can
     start each from the Team panel, or ask you to try again;
   - if you set up the project's Home tab, one short line saying the project's
     overview is on it; nothing more about it, and nothing about your setup
     notes;
   - if the stages changed, which ones you set up or why the tool refused;
   - the first step, after a bold **First step:**, such as the first tickets
     you agreed on, which you'll file when they say go.

Then stop.
