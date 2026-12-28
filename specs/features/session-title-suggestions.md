---
service: omnigent
created: 2026-12-27
---

# Suggest a session title on demand

## Intent

Let a user ask Omnigent to propose a better title for a session from the
conversation so far, review it, and save it. The stored title never changes
until the user confirms. See issue #14957.

## Context

Session titles are generated early, before the work in a conversation is
clear, so a long-running session's title goes stale and the session becomes
hard to recognize in the sidebar.

The existing machinery already generates titles through the session's own
agent and model:

- `BackgroundSessionTitleCoordinator` (`omnigent/server/background_session_titles.py`)
  dispatches to the session's runner.
- The runner's `/v1/sessions/{id}/background-title` endpoint spawns an
  isolated, tool-free harness session and returns a title.
- Two endpoints persist a title: `/auto-title` replaces the deterministic
  first-message title, and `/agent-title` applies title policy to a
  proposal from the `sys_session_rename` tool.

Both of those persist, and both seed from the first message only. Nothing
generates from the conversation so far, and nothing exposes a proposal to the
user without writing it.

There are two rename surfaces:

- the sidebar inline editor (`SidebarEditRow`), opened by the session row
  menu's **Rename** and by ⌘⌥R;
- `RenameSessionDialog`, used by the header menu, the grid, the kanban board,
  and the command palette.

The runner truncates the title prompt to 4,000 characters, and a generated
title normalizes to 100 characters (200 when the user has custom title
instructions).

## Requirements

- R1: A **Suggest title** action, discoverable next to the existing Rename in
  the session row menu, proposes a title from the conversation so far.
- R2: It must never change the stored title. Only an explicit save does.
- R3: It must work for an active session, including one the user already
  renamed manually.
- R4: The suggestion is presented in the rename field, editable, and accepted
  by saving.
- R5: A regenerate affordance lets the user ask again while reviewing.
- R6: Only the session owner may trigger it.
- R7: The request must not be able to overwrite text the user is editing.

## Clarifications

- Q1: Where does the affordance live?
  A1: A menu row directly under **Rename**, opening `RenameSessionDialog` in a
  generating state. Rejected: a sparkle icon inside the inline rename editor.
  That editor is a commit/cancel micro-interaction with `onBlur={commit}`, so
  hosting a ~1 second model call there requires a tooltip, a spinner, a
  disabled check, an error surface, a blur guard, and a race guard inside a
  32px row. An unlabeled sparkle beside ✓/✗ is also ambiguous, which is the
  opposite of the discoverability that motivates the placement. Rejected:
  dialog-only. The sidebar is the most-used surface and owns the menu the
  action belongs in; it would get nothing.
- Q2: How is the prompt built?
  A2: User and assistant text only, skipping tool calls and meta items. The
  first user message takes roughly a third of the budget and the most recent
  ~8 messages take the rest, labelled and kept within the runner's 4,000
  character limit. Sending the first message alone is precisely why titles go
  stale, and the tail carries more signal because that is what changed. Long
  sessions read the tail with `order="desc"` so a full scan is not needed.
- Q3: Does the request persist anything?
  A3: No. The endpoint is read-only, so "nothing changes without confirmation"
  holds by construction rather than by convention. The dialog's Rename button
  is the only write.
- Q4: Is the suggestion editable, or a read-only proposal?
  A4: Editable. The destination is the rename dialog, so the field already
  exists, and a nearly-right suggestion is the common case; forcing
  cancel → Rename → retype is worse than the tidiness of one job per surface.
  The field is disabled while generating, so there is no window in which a
  user can type and be overwritten.
- Q5: Who may trigger it?
  A5: The session owner, like Rename. It is the only rename-adjacent action
  that spends a model call, and that call runs on the owner's model access.
- Q6: Does it honour the auto-name preference or custom title instructions?
  A6: It ignores the `x-omnigent-background-session-titles` header, which
  gates automatic generation only; an explicit click is not automatic. It
  honours saved title instructions, so a user who requires a date prefix gets
  a conforming suggestion.
- Q7: Does it get a command-palette entry?
  A7: Out of scope for v1. The row menu is the discovery path.
- Q8: Is it behind a feature flag?
  A8: No.
- Q9: What about sessions with no live runner?
  A9: The action stays visible and explains that a suggestion is unavailable
  while the session is stopped. Renaming a stopped or archived session is
  still legitimate, and hiding an action is worse than an honest message.

## Acceptance Criteria

- AC1: GIVEN an active session WHEN the user opens the row menu THEN a
  Suggest title row appears directly under Rename, and for a non-owner it is
  disabled with the owner-only reason.
- AC2: GIVEN the Suggest title row WHEN it is chosen THEN the rename dialog
  opens with its field disabled and showing a generating state.
- AC3: GIVEN generation succeeds THEN the field enables containing the
  suggestion, and the stored title is unchanged until the user saves.
- AC4: GIVEN the user closes the dialog without saving THEN the title is
  unchanged and the client stops waiting. A call already shared with another
  caller keeps running so that caller still receives its result.
- AC5: GIVEN generation fails, or the agent type has no title generator THEN
  the field enables with the current title and an inline explanation is shown,
  and manual rename still works.
- AC6: GIVEN a session whose title was set manually earlier WHEN a suggestion
  is requested THEN a suggestion is still produced.
- AC7: GIVEN a child session THEN the request is refused as `not_top_level`
  and the action is unavailable.
- AC8: GIVEN a stopped session with no live runner THEN the request reports
  `inactive` and the dialog explains why.
- AC9: GIVEN repeated triggering while a call is in flight THEN the calls
  dedupe per session rather than paying twice.

## Constraints

- The runner truncates the prompt to 4,000 characters, so the server must
  assemble head and tail explicitly instead of relying on truncation.
- A generated title normalizes to 100 characters, 200 with custom
  instructions, both within the dialog field's 200 character limit.
- `openapi.json` is drift-checked against the live app and must be
  regenerated with `python scripts/dump_openapi.py`.

## Out of Scope

- A command-palette entry or keyboard shortcut.
- An affordance inside the inline rename editor.
- Continuously refreshing titles as a session evolves.
- Enriching titles after archiving (#5908).
- Delaying the initial automatic title (#6114).

## Plan

### Approach

Add a read-only `POST /v1/sessions/{session_id}/suggest-title` that assembles a
prompt from the session's own items, runs the existing background-title
generator, and returns the proposal without writing it. The sidebar row menu
gains a Suggest title item beside Rename that opens `RenameSessionDialog`
already generating; the dialog gains a generating state, a regenerate
affordance, and an inline failure message.

The transcript is untrusted data. The prompt is still wrapped as
`<user_message>` and the generator's instructions still declare that content a
data boundary, so neither a user nor an assistant turn can smuggle
instructions into the title call.

### Affected Components

- `omnigent/server/routes/sessions/routes_core.py`: the new endpoint, the three
  pre-checks that resolve a reason without generating, and the hand-off.
- `omnigent/server/schemas.py`: the response model.
- `omnigent/server/background_session_titles.py`: prompt assembly and a
  coordinator method that always generates and never persists.
- `web/src/shell/Sidebar.tsx`: the owner-gated menu row.
- `web/src/shell/RenameSessionDialog.tsx`: generating, review, and failure states.
- `web/src/hooks/useConversations.ts`: the suggestion client and hook.

### API Changes

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/v1/sessions/{session_id}/suggest-title` | Read-only. Requires edit access. Returns `{ "title": string \| null, "reason": ... }` where reason is one of `not_top_level`, `unsupported`, `inactive`, `generation_failed`. |

Mirrors the sibling `/auto-title` and `/agent-title` endpoints, which also
answer 200 with a reason rather than an error status.

### Risks

- Failure reasons are resolved at the route from state the server already
  holds: the session's harness, and whether its pinned runner is online. That
  keeps the shared generator contract untouched, so the automatic title path
  behaves exactly as before. `RunnerBackgroundTitleGenerator` still folds
  "no live runner" and "harness failed" into `None`, which this endpoint
  reports as `generation_failed` when the pre-checks did not already explain
  the outcome.
- A per-session in-flight dedupe is needed so a double trigger does not pay
  for two model calls.
- The repository convention is to gate web UI on a capability `/v1/harnesses`
  declares rather than on a harness name. This change deliberately does not
  pre-gate: the row stays visible to every owner and an unsupported agent type
  is reported at request time, so no new capability flag is introduced. If
  reviewers prefer a capability, declare one in `_BUILTIN_CAPABILITIES` and
  hide the row when it is absent.
- The user's language must be preserved: the existing language rule keeps the
  title in the user's language, and the transcript is what carries it.

## Tasks

- [x] Server: prompt assembly from session items, head and tail within 4,000 chars.
- [x] Server: coordinator method that always generates and never persists.
- [x] Server: report `unsupported` and `inactive` from the session's harness
  and its runner's liveness, without touching the shared generator contract.
- [x] Server: `POST /sessions/{id}/suggest-title` with owner gating and dedupe.
- [x] Regenerate `openapi.json`.
- [x] Tests: server endpoint and prompt assembly.
- [ ] Web: suggestion client and hook.
- [ ] Web: owner-gated row menu item opening the dialog in a generating state.
- [ ] Web: dialog generating, review, error, and cancel states.
- [ ] Tests: web dialog and row menu.

## Verification

- `pytest tests/server/test_session_title_suggestion.py` covers the read-only
  contract, prompt assembly, owner gating, child sessions, unsupported agent
  types, stopped sessions, and dedupe.
- Web tests cover the row menu gating, the generating to review transition,
  cancel, and a failure that leaves the title intact.
- Manual: a screen recording showing the row menu, the suggestion arriving in
  the dialog, editing it, and saving, plus a failure case.
