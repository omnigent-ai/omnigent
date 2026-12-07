# Factory project Rules navigation

Factory projects with explicit beta availability show Rules beside Board and
Summary. Board stays the default. This view is a navigation shell; full policy
contents are not part of this slice.

## Sub-features

- `navigation`: `tab=rules` selects Rules. `rules_section=tools` selects Project
  tools; absent/unknown values select Overview. This parameter is independent
  of Summary's `section`. View and section links push normal browser history.
- `mounted-state`: Board, Summary and Rules stay mounted. Desktop view switches
  retain the selected ticket/chat, unsent drafts, Summary window and board scroll.
  A phone's open ticket still fills the screen; closing it reveals the selected
  view. Rules has a scroll position per project and section.
- `tools`: Open Team reuses the toolbar's Team dialog. Editors can open the
  existing Stages dialog; only owners get the project-settings shortcut. These
  dialogs retain their server-side checks. No new editor or settings endpoint.
- `overlays`: Team and Files remain adjacent. Files and Close keep their existing
  replacement-navigation behavior and folder state. Ticket Close removes ticket
  and chat while retaining the selected view. Starting a board search selects Board.
- `gates`: No Rules view or new Rules read with Factory or beta unavailable.
  The Rules shell itself makes no request, including while hidden. Dialog reads
  start only when explicitly opened. Session-project navigation is unchanged.

## How to get to it (user POV)

Open a Factory project with beta availability, select Rules, then Project tools.
Use Back to return to Overview; use Summary or Board without losing an open
ticket's draft. Direct links may use `tab=rules&rules_section=tools`.

## Driving it with the repro environment

Preconditions: A Factory-enabled server and a project with beta availability.

`web/src/projectHome/FactoryTicketBoard.test.tsx` extends the existing navigation
journey with a Factory/beta grid, section/history, retained ticket/comment and
scroll, Files close and the existing Team dialog. Header and Team tests retain
their existing coverage. At a narrow layout, navigate through Rules and Project tools, then return to Board
and check that its lane remains at the same scroll position.

## Gotchas

Home, the global shell, the right tools rail, a new editor and detailed mandate,
stage, team/routing or work-rule contents remain outside this view-shell PR.
