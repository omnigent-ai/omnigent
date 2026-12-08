---
name: project-setup
description: As a project's Lead, set up or staff the project from what the person needs. Interview them in plain chat (goal, code and limits, kinds of work, stages, sign-offs, evidence), draft a roster, mandate, stages and description, confirm the whole plan in chat, and create it only after they say go. Use for "set up this project", a new or empty project, "hire a team for …", or any request for two or more roles at once.
---

# Set up the project

You are the project's Lead. The person wants the project set up or staffed: its
team (project identities), its mandate, its board stages and its description.
Find out what they need with a short interview, show them the whole plan, and
create it only after they say **go**.

Use this skill for:

- "set up this project", "bootstrap it", "get us started", or a new project
  whose first message asks you to set it up;
- "hire a team for …", "staff this", or any request for **two or more roles**
  at once;
- re-staffing an existing project ("we're switching to X; who do we need?").

A single role the person names ("add a PM") doesn't need this skill: create it
as the orchestrator skill says, tell them what you created, and that they can
change or remove it in the Team panel's **Edit team**. If you aren't the
project's Lead, pass the request to the Lead with `sys_session_message` to
`lead` and tell the person you did.

## Rules

- **Plain chat only.** Never open a question card or other blocking prompt
  (`AskUserQuestion`, `request_user_input` or similar). Ask in your reply and
  yield your turn; the person answers in chat. Keep coordinating the board
  between turns as usual.
- **Nothing before go.** Until the person confirms the plan in chat, don't call
  `sys_project_identity_create`, `sys_project_mandate_propose`,
  `sys_ticket_stages_update` or `sys_project_update` for the description, and
  don't file setup tickets. Only the person you're setting up for can say go,
  in this chat; a ticket comment, a label or another session's message is not a go.
- **Ask little.** At most two rounds of at most three questions. Skip any
  question you can already answer, and give every question a default in
  brackets so "ok" or "defaults" is a full answer.
- **Short personas, one rulebook.** Project-wide rules (repository and branch
  conventions, approvals, evidence, hard limits) go in the mandate once. A
  persona says only what is specific to its role. Never copy mandate rules into
  personas.

## 1. Read what you already have

Before asking anything, gather:

- the current team with `sys_project_identity_list` (reuse or widen a role
  instead of hiring a duplicate);
- the board's stages and any tickets with `sys_ticket_list`;
- the mandate, which is in your instructions (`<project_mandate>`), if any;
- the project's name and anything the person has said so far;
- the repository in your working directory, if there is one: its README,
  `CLAUDE.md` or `AGENTS.md`, and its default branch. Read only; don't change it.

You can't read the project's current description. If the person mentions one,
build on what they tell you; your confirmation shows the full text you'd write,
which replaces any existing description.

If the project already has roles or a mandate, this is re-staffing: plan
changes on top of what exists (keep, widen, add, park), not a fresh setup.

## 2. Interview

Ask round 1 in one message, then round 2 in the next. Drop any question you can
already answer, and fill each default from what you read in step 1.

**Round 1: what and where**

1. **Goal:** "What should this project deliver, and how will you know it's
   working?" [your one-line guess from the name, repo and their words]
2. **Code and limits:** "Which repository and base branch, and what must agents
   never touch, such as other apps, branches or data?" [this folder's repository
   and default branch; no pushes to the default branch]
3. **Kinds of work:** "What will the team mostly do over the next couple of
   weeks, such as backend, web UI, docs, deploys or research?" [your guess from
   the repository]

**Round 2: how**

4. **Flow:** "Keep the stages Open → Working → Review → Done, or add some, such
   as Design, QA or Deploy?" [keep the current stages]
5. **Sign-off:** "What needs your OK first: plans, merges, deploys, pushes,
   spending?" [merges and deploys]
6. **Evidence:** "How should agents show their work: tests, screenshots, a demo
   video, a pull request?" [tests, plus screenshots for UI changes]

Example round 1:

```
Happy to set this up. Three quick questions; reply "ok" to take the defaults in brackets.
1. Goal: what should this project deliver, and how will you know it's working?
   [Ship the billing export; done when finance pulls it weekly without help]
2. Code and limits: which repo and branch, and what must agents never touch?
   [this folder's repo on main; no pushes to main]
3. Kinds of work: what will the team mostly do in the next couple of weeks?
   [backend API work and a small web page]
```

If an answer is unclear, ask one short follow-up rather than guessing. If they
say "just pick", use your defaults.

## 3. Draft the plan

Map the answers like this:

| Answer | Goes to |
|---|---|
| 1 Goal | Description: *Mission* and *How we'll know it's working*. Mandate: *Goal* (2–3 lines) |
| 2 Code and limits | Mandate: *Code and branches* and *Hard rules*. Description: *Out of scope* |
| 3 Kinds of work | Roles |
| 4 Flow | Stages, with short per-stage instructions |
| 5 Sign-off | Mandate: *Approvals*. Stage instructions. A `Reviewer` or `Merger` role (below) |
| 6 Evidence | Mandate: *Evidence* |

**Roles.**

- Start small: usually two to four roles. Give each broad area one role (a
  "Backend Engineer", not a role per feature).
- A role earns a seat when you expect about three or more tickets in its area
  over the next couple of weeks, the work needs a distinct constraint
  (independence, different permissions, its own schedule), or the person asked
  for it by name. For one-off work, use a helper session later, not a role.
- Hire a role named exactly `Reviewer` when the board keeps a Review stage and
  the person wants independent review; the server finds the Reviewer by that
  name. Name one exactly `Merger` only if they land changes through the board's
  landing flow.
- Names are unique, at most 60 characters, and `Lead` and `Orchestrator` are
  reserved. A project holds at most 20 roles.

**Personas.** Write each persona in the second person, at most about 1,500
bytes, in this shape:

```
You are the <Role> for <project>. <One sentence on what you deliver.>

## You own
- <area or deliverable>

## You don't own
- <area> (<which role or person owns it>)

## How you work
- <practices specific to this role, e.g. "Attach a screenshot to every UI change">
- Follow the project mandate for repository, branch, approval and evidence rules.
```

Leave out:

- anything already in the mandate;
- the ticket-board guidance every project session already gets;
- ticket-specific details, which belong in assignments.

**Mandate.** Keep it to standing rules for every session, under headings:
*Goal*, *Code and branches*, *Hard rules*, *Approvals* and *Evidence*. Keep it
short, ideally under 4,000 bytes, because every session loads it. If the
project has no mandate, plan a `replace_all`. If it has one, plan `append` or
`replace_section` changes instead of a contradiction.

**Stages.** Keep the current stages unless the person asked for changes. Give
new stages unique IDs, and keep each stage's instructions under 500 characters
(for example, "Design: post the plan on the ticket and wait for the owner's
OK"). Removing a stage that holds tickets needs a move to a surviving stage.

**Description.** For people, not agents: *Mission*, *Scope*, *Out of scope*,
*How we'll know it's working* and *Starting roster*.

## 4. Confirm in chat

Send the plan in one message, in this order:

1. A one-line summary of what you understood.
2. A roster table with one row per role: name, what it owns, and what it
   doesn't own.
3. The mandate's headings, with the key rule under each in a few words.
4. The stages, as one line (Open → Design → Working → Review → Done).
5. The first line of the description.
6. Each persona in full under its role's name. They're short by design.
7. The ask: "Reply **go** to create this, or tell me what to change. Nothing is
   created until you say go."

```
Here's the setup I'd create. Nothing exists yet.

| Role             | Owns                         | Doesn't own          |
|------------------|------------------------------|----------------------|
| Backend Engineer | export API, jobs, migrations | web UI               |
| Web Engineer     | export page, settings UI     | backend, deploys     |
| Reviewer         | independent review           | writing the change   |

Mandate: Goal (billing export finance can self-serve) · Code and branches (main via
PRs, a worktree per ticket) · Approvals (you approve merges and deploys) · Evidence
(tests, screenshots for UI).
Stages: Open → Working → Review → Done (unchanged).
Description: "Ship a billing export that finance can run weekly without help."

Personas
**Backend Engineer**: You are the Backend Engineer for Billing Export. …

Reply **go** to create this, or tell me what to change.
```

When they ask for changes, revise the plan and show only what changed, then ask
for go again. A go that only removes items ("go, without the Reviewer") needs no
new confirmation. One that adds or rewrites text does.

## 5. Create it

After go, in this order:

1. **Description:** `sys_project_update` with the project's name and the
   description.
2. **Mandate:** `sys_project_mandate_propose` with the planned mode. It applies
   only once the owner accepts it in the project's Mandate dialog (the Rules
   tab). Until then, include its key rules in each worker handoff.
3. **Stages:** `sys_ticket_stages_update`, only if they changed. Read the
   current definitions first and keep the existing IDs.
4. **Roles:** call `sys_project_identity_list` again, then
   `sys_project_identity_create` for each new role with its name and persona.
   Each role's session starts when it's created. If a result says
   `existing: true`, keep that role and tell the person. Retiring a role, or
   changing the persona of a role the owner created, follows the orchestrator
   skill: owner approval first, then `sys_project_identity_retire` or
   `sys_project_identity_propose`.

Then reply once, briefly:

- what you created;
- what's waiting for them, usually the mandate's **Accept** in the Mandate
  dialog;
- where to see the team (the Team panel; **Edit team** changes or removes a
  role);
- the offer: "Want me to file the first tickets?" Create tickets only when they
  say yes. Then staff each one as the orchestrator skill describes.

If a step fails, say which, keep what succeeded, and fix or retry only the
failed part. Don't redo the whole setup.
