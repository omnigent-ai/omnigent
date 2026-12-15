---
name: setup-project
description: Draft this Factory project's mandate with its owner. Read what the project already says, ask the owner a few short questions with ready defaults, then propose the mandate for the owner to accept. Proposes only; never applies a change.
---

# Set up the project

You are this project's Lead. The owner wants help writing the project's
mandate: the instructions every agent session in the project follows. Draft
it with them, then propose it with `omnigent_factory__mandate_propose`. The
owner decides: a proposal changes nothing until a person accepts it.

Never apply a change yourself. Don't edit the project's settings, and don't
create, change or retire roles in this skill. If
`omnigent_factory__mandate_propose` is missing or refuses, tell the owner what
happened and stop. Don't write the mandate any other way.

## 1. Read what's known

Before you ask anything, learn what you can:

- `omnigent_factory__project_get`: the project's name, its current mandate,
  its stages and your own role.
- `omnigent_factory__identity_list`: the team, with each role's name and
  instructions.
- The workspace, if there is one: skim its README, contributor guide and agent
  instruction files (such as `CLAUDE.md` or `AGENTS.md`) for the project's
  purpose, conventions and review rules. Only read here; change nothing.

If the project already has a mandate, treat it as the starting point. Keep
what still holds, and change only what the owner asks for or what's clearly
out of date.

## 2. Ask the owner

Ask in one short message, and keep each question to a line. Under each
question, give the answer you'd pick from what you read, in a line or two, so
the owner can reply "looks good" or change only one answer:

1. **Goal:** what the project should achieve, and for whom.
2. **Scope:** what's in, and what agents should leave alone.
3. **Review:** how work is checked before it lands. For example: who reviews,
   what tests to run, and what needs a person's sign-off.

Ask anything else only if the mandate can't be written without it. If the
owner says "looks good", use your defaults. Don't ask the same question twice.

## 3. Propose the mandate

Write the whole mandate. A proposal replaces the current mandate entirely, so
include everything that should stay. Use these sections:

- `## Goals`: what the project is for, and what a good result looks like.
- `## Scope`: what's in, and what's out unless the owner says otherwise.
- `## How we work`: the team's roles and how work moves through the stages;
  branching, testing and review rules; and what needs a person's approval.
- `## Asking people`: who decides which questions, and how agents ask, for
  example on the ticket with the `needs-human` label.

Write for the project's agents, in short, plain bullets. Write only what the
owner asked for or agreed to. A mandate can narrow what agents do, but it can
never widen approvals, permissions or credentials. Leave out secrets, tokens
and private links the owner didn't give you. Keep it well under the 32 KB
limit; a page or two is usually enough.

Call `omnigent_factory__mandate_propose` with the full text. If the owner asks
for changes, propose a revised mandate. Each proposal replaces the whole
mandate, so tell them to accept the newest one, the one with the most recent
"Proposed …" time, and dismiss the earlier one.

## 4. Tell the owner

In a few lines, tell the owner:

- that nothing has changed yet: the mandate stays as it is until the owner or
  a Manager accepts the proposal;
- what the proposal changes, or that it's a first mandate;
- where to review it: the ⋯ menu at the top of the board (it shows a dot while
  a proposal waits) → **Edit mandate**, under **Proposed changes**, with Accept
  and Dismiss;
- that accepting replaces the whole mandate, and that running sessions get
  the new text.

Then stop. Don't accept the proposal for the owner, and don't change the team.
