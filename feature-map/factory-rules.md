# Factory project Rules

Factory projects with explicit beta availability show Rules beside Board and
Summary. Board stays the default. Rules reads existing settings and bounded
identity/share pages; edits remain in the existing dialogs.

## Sub-features

- `navigation`: `tab=rules` selects Rules. `rules_section=tools` selects Project
  tools; absent/unknown values select Overview. This key is independent of Summary's
  `section`. View and section links push normal browser history.
- `mounted-state`: Board, Summary and Rules stay mounted. Desktop switches retain
  ticket/chat, unsent drafts, Summary window and board scroll. Phone ticket overlays
  cover the main view. Rules scroll is retained per project and section.
- `contents`: Overview shows mandate, stages/review stage, configured ticket kinds,
  start guidance and landing profiles. It does not infer effective sign-off policy
  or product approvers; unsupported fields are explicitly unavailable.
- `team`: Roles, router and ordered reviewers use identities pages of at most 100,
  loaded explicitly, with no per-row requests. Unloaded names use IDs. Full role
  instructions stay in Team.
- `access`: Own access comes from settings. Only Managers/owners request shares;
  only owners see board readers when returned. These are not product-approver roles.
- `dialogs`: Mandate, team/routing and access edits need Manager. Stage editing
  needs Editor, with review-stage changes still owner-only. Project settings is
  owner-only here. Shortcuts reuse the existing dialog hosts; work-rule editing
  and effective-policy explanations are unavailable.
- `refusals`: An identities 401/403/404 hides cached Rules values and latches an unavailable
  state until reload. Sharing refusals hide only cached shared access and refresh
  the caller's access; an unsupported sharing route also hides only shared access. Other
  read failures hide their source's values and allow retry.
- `gates`: Factory/beta off means no Rules view or new read. Roster/share reads
  start only while Rules is active. Opening Rules writes nothing. Team and Files
  stay adjacent; Files/Close preserve replacement-navigation and folder behavior.

## How to get to it (user POV)

Open an enabled Factory project and select Rules. Read Overview or open Project
tools. An authorized Edit link opens the existing dialog. Switch views with an
unsent ticket comment, then return: the ticket and draft remain.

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
