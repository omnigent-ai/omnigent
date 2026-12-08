# Factory project Rules

Factory projects with explicit beta availability show Rules beside Board and
Summary. Board stays the default. Rules reads existing settings and bounded
identity/share pages; edits remain in the existing dialogs.

## Sub-features

- `navigation`: `tab=rules` selects Rules. `rules_section=tools` selects Project
  tools; absent/unknown values select Overview. This key is independent of Summary's
  `section`. View and section links push normal browser history.
  Ticket search (the board toolbar's, or a phone's header search) leaves Rules for
  Board, removes `tab`, and keeps the other URL parameters, including an open ticket and chat.
- `mounted-state`: Board and Summary stay mounted; Rules contents mount on the first
  Rules visit and then stay mounted. Desktop switches retain ticket/chat, unsent
  chat messages and ticket drafts, Summary window and board scroll. Phone ticket overlays
  cover the main view. Rules scroll is retained per project and section.
- `contents`: Overview shows mandate, stages/review stage, configured ticket kinds,
  start guidance and landing profiles. It does not infer effective sign-off policy
  or product approvers; unsupported fields are explicitly unavailable.
  Invalid stored work rules are shown as needing owner repair, separately from an
  older server that does not return work rules.
- `team`: Roles, router and ordered reviewers use identities pages of at most 100,
  loaded explicitly, with no per-row requests. Unloaded names use IDs. Full role
  instructions stay in Team.
- `access`: Own access comes from settings. Only Managers/owners request shares;
  only owners see board readers when returned. These are not product-approver roles.
- `dialogs`: Mandate, team/routing and access edits need Manager. Stage editing
  needs Editor, with review-stage changes still owner-only. Project settings is
  owner-only here. Rules opens Share and Team from the board’s own state
  (`rulesDialog` and `teamOpen`), and the header’s ⋯ menu also opens Share.
  Rules hosts the existing Stages, project settings and dedicated Mandate
  dialogs; the header also opens the Mandate dialog. Work-rule editing and
  effective-policy explanations are unavailable.
- `refusals`: An identities 401/403/404 hides cached Rules values and latches an unavailable
  state until reload. Sharing refusals hide only cached shared access and refresh
  the caller's access; an unsupported sharing route also hides only shared access. Other
  read failures hide their source's values and allow retry.
- `gates`: Factory/beta off means no Rules view or new read. Roster/share reads
  start only while Rules is active. Opening Rules writes nothing. The Team and
  Files tools stay beside the board; Files and its close preserve
  replacement-navigation and folder behavior.

## How to get to it (user POV)

Open an enabled Factory project and select Rules. Read Overview or open Project
tools. An authorized Edit link opens the existing dialog. Switch views with an
unsent ticket comment or chat message, then return: the open panel and draft remain.
Use the ticket search beside the board's filters to return to matching tickets on
Board. Phones open the same search from the header.

## Driving it with the repro environment

Preconditions: A Factory-enabled server, beta availability and a project shared
with a Viewer and Manager.

Open `?tab=rules` as each caller. Check their readable sections and permitted Edit
links. Load another roles page, open Edit mandate as Manager, save in its dedicated
Mandate dialog without losing a ticket's unsent comment. Check browser Back between
Rules sections. `FactoryTicketBoard.test.tsx` covers navigation and a permission,
older-server and refusal journey through the HTTP boundary.

## Gotchas

Configured landing profiles do not resolve a particular ticket's current sign-off
policy. Missing fields are not empty policy. Board readers are owner-only and
shares exclude the owner. Home, the global shell, the right rail, a new editor,
product-approver management and ownership transfer remain outside this view.
