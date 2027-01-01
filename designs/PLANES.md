# Server planes

A plane is the part of the server responsible for a set of routes, writes
and workers. There are two planes, project and session. The default
`create_app(plane="all")` runs both in one process. The supervisor can run
them in separate processes sharing a database
(`omnigent/server/app.py:2519`, `omnigent/planes/supervisor.py:516`).

## Ownership

**The target is for the project plane to own all project-keyed writes.** This includes
notification delivery and retention. See [Current exceptions](#current-exceptions)
for work the session process still handles.

Follow the state being changed. Adding a session to a ticket changes the
project's record of work. Delivering a turn to that session changes its
conversation. The project plane owns the link and the session plane owns
the turn, even when both requests carry the same project id
(`omnigent/factory/ticket_store.py:2803`, `omnigent/planes/handlers.py:116`).

The project plane owns the following state and the background work that
updates, retries or removes it.

- Projects and their settings (`projects.config`), identities and shares
  (`omnigent/db/db_models.py:976`, `:1000`, `:1352`, `:1414`).
- Tickets, their number counters and session links. Labels live in
  `project_tickets.tags`. Comments are events in `project_ticket_events`.
  That same table is the notification outbox. The delivery worker updates
  each event's notification state and delivery metadata
  (`omnigent/db/db_models.py:1085-1086`, `:1198`, `:1207`, `:1245`, `:1297`,
  `omnigent/factory/ticket_store.py:1933-1937`, `omnigent/factory/notifications.py:1`).
- Project agents, files, file comments and board read markers. Files and
  comments use a reserved id derived from the project id in the shared
  `files` and `comments` tables. Read markers use a per-project preference key
  (`omnigent/factory/project_agents.py:1`, `omnigent/factory/files.py:1`,
  `omnigent/factory/file_comments.py:1`, `omnigent/factory/seen.py:40`).
- Project memory, usage, cost totals and Slack links. The beta store keeps
  project documents and events. A Slack binding and its workspace channel
  claim change together (`omnigent/db/beta_factory_models.py:46`, `:109`,
  `omnigent/factory/beta/store.py:1`, `omnigent/factory/beta/slack_link.py:291`).
- Project-scoped automation settings, including a Slack link's watcher.
  A scheduled task can have a project assignment, and a link can also own
  a watcher through its saved task id (`omnigent/db/db_models.py:2191`,
  `omnigent/factory/beta/slack_manager.py:1070`).

The session plane owns sessions, conversations, their items and labels,
runners and hosts. The transcript belongs to session even when the
conversation belongs to a project (`omnigent/db/db_models.py:1471`, `:1586`,
`:1698`, `omnigent/server/app.py:2897`).

## Cross-plane access

Use a narrow call in `omnigent/planes/` for another plane's writes. The
project process can only read the conversation store through listed methods.
Session has no equivalent store guard (`omnigent/server/app.py:2768`,
`omnigent/planes/guards.py:9-11`, `:16`).

The supervised pair wires turn delivery over HTTP. Only tests construct
`HttpRoleSessions` and `HttpSessionEvents`. Paths below are relative to
`omnigent/`.

- **Turn delivery (project to session).** Project installs `HttpTurnDelivery`
  and session opens a private listener (`planes/listeners.py:75-79`, `:83-85`).
  `deliver` submits a turn and `withdraw_forwards` drops unclaimed inputs
  from a removed Slack link (`planes/api.py:71`, `:75`, `planes/handlers.py:116`, `:162`).
- **Ticket writes (session to project).** The optional `TicketWrites` boundary
  serves create, update, comment and cross-project intake through a ticket-only
  private app, authenticated with the same plane token as turn delivery.
  Split session installs `HttpTicketWrites`; its HTTP client is lazy. The live deployment gate
  `ticket_writes_enabled` defaults off; off or without a writer, tools and intake
  keep their existing local actions. On, each write sends one request without
  retries. Proven connection or route refusals select the caller's original local
  action, with no second receiver. During this gated transition, these writes
  remain local when the gate is off or the remote write was never sent; an
  ambiguous outcome requires re-reading the ticket before retrying. The project
  handler pushes collected changes through the existing ticket-write handler
  (`planes/ticket_writes.py`, `planes/handlers.py`, `planes/http_client.py`).
- **Role sessions (project to session).** Session exposes `RoleSessions.create`
  and uses it locally. Project has `role_sessions = None`, so a role start
  there fails with `RUNNER_UNAVAILABLE` before calling `create`
  (`planes/handlers.py:183`, `:196`, `server/app.py:3796-3802`,
  `factory/identity_sessions.py:553-557`). Only in-process `discard` can
  archive an unused candidate (`planes/inprocess.py:320`, `planes/http_client.py:188`).
- **Session events (session to project).** `SessionEvents.ready` and `probe`
  check support. `send` batches turn endings and cost increments
  (`planes/api.py:129`, `:133`, `:137`). The pair never mounts
  `create_project_plane_app` or starts the remote sender. Session uses
  local hooks (`planes/handlers.py:217`, `:223`, `server/app.py:3166-3168`,
  `factory/runtime.py:844-845`).

## Current exceptions

The target routes for project are `/v1/projects`, `/v1/factory` and their
descendants. Only `/health` is shared (`planes/routes.py:20`, `:40-43`).
Session takes public requests and forwards `GET /v1/projects/{project_id}/factory`
and nine ticket write routes to project (`planes/routes.py:24-37`,
`planes/listeners.py:54-56`, `server/app.py:7353-7354`, `:7364-7370`).
The nine ticket routes delete all tickets, create tickets, reassign owners,
edit tickets, add comments, approve sign-offs, link or unlink sessions and
mark tickets read.
Other mounted writes under both prefixes still run on session, including PUT
on the Factory settings path (`factory/module.py:269-270`, `:283`).

These examples include session routes and workers outside those prefixes.
Tools, callbacks and raw SQL have not been checked exhaustively.

- Conversation project membership (`db/db_models.py:891-894`). Session
  sets or clears it on PATCH, inherits it on sibling creation and can
  carry it into a fork (`server/routes/sessions/routes_core.py:5942`,
  `:2263`, `:6868`). Create, role continuation and import also save it
  (`server/routes/_sessions/orchestration.py:14385`,
  `:15444`, `server/routes/imports.py:475`).
- Project creation, edits and deletion, including Factory cleanup
  (`server/routes/projects.py:236`, `:404`, `:453`, `:460`). Session also saves
  the user's project order (`server/routes/projects.py:333`).
- Factory opt-in, settings, stages, grants and revocations
  (`factory/module.py:283`, `:304`, `:328`, `:359`, `:406`) and session
  defaults for a project (`factory/session_defaults.py:176`).
- Factory MCP tools still link or unlink sessions
  (`factory/tools.py`, `factory/tickets.py`). Removing a stage can move its tickets
  (`factory/module.py:328`, `factory/project_settings.py:852`,
  `factory/ticket_store.py:3706`).
- Identity creation, edits, deletion, retirement, restoration and router
  and reviewer selection (`factory/identities.py:319`, `:389`, `:410`, `:432`,
  `:455`, `:478`, `:554`), plus placement (`factory/identity_placement.py:400`, `:444`).
  Session binds a role, rebinds it on continuation and can archive the Lead
  (`factory/identity_sessions.py:205`, `:971`, `server/routes/sessions/routes_core.py:7531`).
  Session deletion releases the binding (`server/app.py:3759`,
  `factory/runtime.py:492`). Session also forks and promotes project
  agents (`factory/project_agents.py:75`, `:89`).
- File registration, replacement, moves and deletion, saved links and
  ticket attachment events (`factory/files.py:449`, `:431`, `:671`, `:754`,
  `:354`, `:725`, `:467`, `:246`). Folder creation and deletion
  (`factory/file_folders.py:196`, `:204`), file comments
  (`factory/file_comments.py:174`, `:246`, `:275`) and memory writes and
  deletes (`factory/beta/memory.py:235`, `:254`).
- Project and role KPI revisions (`factory/beta/kpis.py:263`, `:102`) and
  attribution refresh (`factory/beta/kpi_values.py:749`, `:759`). Session
  creates, accepts and dismisses mandate proposals. Accepting with or
  without edits updates project settings (`factory/beta/mandates.py:261`,
  `:342`, `:355`, `:369`, `:329`). Resolving a session's proposal sends it an
  automatic outcome notice; `project_get` lists open proposals with a marker for
  those made by the calling session.
- Snapshot refresh for merged pull requests and storage of line statistics
  (`factory/beta/pr_metrics.py:704`, `:448`). The GET that lists merged pull
  requests can save and advance cursors (`factory/beta/pr_metrics.py:660`,
  `:241`, `:285`).
- Project assignment on automation creation and update
  (`server/routes/scheduled_tasks.py:1701`, `:2124`, `:3200`), Slack link
  creation, removal and pause or resume (`factory/beta/slack_link.py:291`,
  `:390`, `:977`) and watcher creation, updates, repair and removal
  (`factory/beta/slack_manager.py:1075`, `:912`, `:1101`, `:675`,
  `factory/beta/slack_link.py:938`).
- Project skips Factory worker startup (`server/app.py:2995`, `:3041`).
  Session starts notifications and board scans (`server/app.py:3386`),
  which reserve and settle deliveries and append reminders
  (`factory/notifications.py:810`, `:830-831`, `:948`, `:966`, `:1067`, `:1311`,
  `factory/board_scan.py:387-388`).
  Session also starts hooks and retention (`server/app.py:3168`, `:3172`)
  that record usage and cost and purge project data
  (`factory/beta/usage.py:165`, `factory/beta/cost.py:261`,
  `factory/runtime.py:2108`, `:2111`).

## How to add a write

1. Identify the owning record, including any project scope in a shared table.
2. Put the write, its retries and its cleanup on the owning plane.
3. Use a narrow plane call for any work the other plane must do.
4. Check `PROJECT_SERVED_NOW` in `planes/routes.py` for routing,
   `server/app.py` for worker startup and `CONVERSATION_READS` in
   `planes/guards.py` for allowed reads. Use `make_named_managed_session_maker`
   for store queries (`db/utils.py:1303`) and follow the
   [feature flag rules in CLAUDE.md](../CLAUDE.md#feature-flags).
