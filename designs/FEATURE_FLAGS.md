# Release feature flags

Omnigent release features are deployment-wide, temporary rollout switches. They
are not authorization controls or user preferences.

## Configuration

Set the comma-separated `OMNIGENT_FEATURES` environment variable and restart or
redeploy the server:

```bash
OMNIGENT_FEATURES=usage_page,harness_install
```

Unset or empty uses the defaults below. A name enables a feature; `-name`
disables it. Explicit disables win regardless of order, so appending
`-claude_osc_status` is a kill switch even if `claude_osc_status` is also present.
Unknown names, including unknown negative overrides, fail startup. Retired names
(`custom_agents_settings_ui`, `floating_panes`, `gadgets`, `sidebar_saved_views`) are
ignored with a startup warning, with or without `-`.
The former `OMNIGENT_HARNESS_INSTALL_ENABLED` switch is rejected with a
migration hint; use `OMNIGENT_FEATURES=harness_install` instead. The built-in provider resolves
the set once at startup. Each `GET /v1/info` returns frontend-visible values
under `features`. Reloading the web app requests the latest values.

`omnigent/server/feature_flags.py` is the source of truth for known keys and
lifecycle metadata.

## Per-device UI overrides

Web flags listed in `OVERRIDABLE_UI_FEATURES` (`web/src/lib/uiFeatureOverrides.ts`)
that the server reports can be set to On, Off or Automatic in one browser from ⌘K →
**Override UI feature flag…**, without changing the server. The choice is saved
in that browser for the UI's exact origin, so under `just dev ui` it stays with
the local UI address whichever `--server` is picked, and switching scheme or
port (`--https`, `--prod`) means setting it again. It applies only while the
QuickPick palette is on; where `quick_pick_palette` is off, search ⌘K for **Enable feature
preview: new QuickPick command palette** first. Add a new web flag to that list
when people should be able to try it before it ramps;
`tests/server/test_ui_feature_overrides.py` checks which flags qualify.

## Inventory

| Key | Default | Owner | Review by | Purpose |
| --- | --- | --- | --- | --- |
| `codex_plan_at_launch` | On | Server | 0.22.0 | Allows the new-session composer to start Codex in Plan mode. Missing or disabled support disables this launch option; connected hosts must also advertise support. |
| `child_questions_to_parent` | Off | Server | 0.34.0 | Offers supported informational child questions to their immediate parent for 60 seconds. Reads the live flag before registration and again at handoff transitions. Off, it adds no reads, inbox items, wakes or timers; existing cards and the 120-second notifier remain. On, each new question reads the child and parent by primary key (two SELECTs each, without labels), resolves their harnesses (up to one agent read each, plus a session lookup for a session-scoped agent), routes one bounded inbox item to the parent runner and uses its existing wake delivery. No polling or new expiry timer. Cards remain available to humans. Disabling falls back at the next transition; unsupported runners fall back immediately. State and deduplication are bounded and process-local, so restarts or other replicas cannot recover a parent handoff. |
| `session_orchestration` | On | Server | 0.22.0 | Private-owner peer messages and independent workers. Append `-session_orchestration` and restart every server replica to refuse new orchestration; already accepted work may finish. Existing reads and child operations remain available. Server-only; not exposed in `/v1/info`. |
| `sibling_sessions` | On | Server | 0.24.0 | Enables Add nested agent, same-sandbox fork selection, and new sibling creation through JSON, uploaded agents and MCP. Append `-sibling_sessions` to disable new nested creation. Existing sessions, family metadata and shared-sandbox cleanup protections remain available while off. |
| `sibling_room_precheck` | Follows `serving_capacity` | Server | 0.32.0 | Before storing a new nested agent, checks that its family has room, and refuses a full family with the same `invalid_input` error the family join gives, so a refused create writes nothing. A family with at most 98 stored members costs three reads: the source's session row, its metadata row and a capped read of the family's member ids (at most 99). A family with 99 or more, one free slot included, also takes a separate transaction that rechecks it under the family lock and is rolled back. The join still decides under its lock, so racing creates for the last slot still end at the cap. Off, a full family is refused after the session is stored and then deleted, as before. Until a deployment names it, it takes `serving_capacity`'s value. Server-only; not exposed to the frontend. |
| `scripted_sessions` | On | Server | 0.24.0 | Lets `sys_session_create` place a session on an owned connected host (`placement="host"`, `host_id`, absolute `workspace`, optional `git` worktree) and accept `project_id`, and enables `sys_session_link_pr`. Source privacy, host ownership, workspace validation, destination policy and target edit checks still apply. Append `-scripted_sessions` to refuse them; the `scripted_sessions` capability in `/v1/info` reports the value. Server-only; not in `features`. |
| `automations` | On | Server | 0.27.0 | Deployment-wide control for automation APIs, UI entry points, agent tools and both schedulers. Append `-automations` and restart every server replica to disable them, preserving saved tasks and run history. Existing agent sessions continue. The `automations_enabled` capability reports availability. See [disabling automations](../docs/AUTOMATIONS.md#disabling-automations). |
| `automations_v2` | On | Server | 0.20.0 | Shared backend/UI rollout for automation improvements: scheduling, run management, execution targets and UI. Currently selects the DB scheduler instead of per-task timers and is exposed to the frontend. Requires a transactional store; a multi-replica deployment also supplies host ownership, and coordinated restart and startup draining are required when switching schedulers, including on the upgrade that turns it on. Append `-automations_v2` to keep the per-task timers, for example on Cloudflare D1. A server without a scheduled-task store runs no scheduler either way. See the [scheduler integration contract](../omnigent/server/scheduled/README.md). |
| `one_time_automations` | Off | Server | 0.24.0 | Lets the server create one-time (`COUNT=1`) automations, including `sys_reminder_set` reminders, accept `first_run_at`, and advertise `scheduled_task_one_time`. Needs `automations_v2`. The database scheduler runs one-time rules whether or not this is on, so roll out in two steps: upgrade every scheduler process that polls the shared database, then enable it; an older database scheduler pauses one-time tasks as invalid. Before downgrading, turn it off and delete pending one-time automations. Server-only; not exposed to the frontend. |
| `automation_retries` | Off | Server | 0.27.0 | Lets automations save `max_retries` above 0, gives a new automation that leaves it out 2 (a trigger or a reminder gets none), and advertises `scheduled_task_retries`, which shows **Retries** in the automation dialog. Needs `automations_v2`. Roll out in two steps: upgrade every scheduler process that polls the shared database, then enable it; an older database scheduler starts a waiting retry even once the automation's next occurrence is due. Turning it off refuses new retry settings, gives new automations none, and hides the control; automations that already have retries keep them until `max_retries` is set back to 0. Server-only; not exposed to the frontend. |
| `automation_deferred_starts` | Follows `serving_capacity` | Server | 0.32.0 | When a scheduled run's runner launches but can't connect while its host reports it alive, as under a rate limit, the run fails `rate_limited` and starts again after a jittered wait (30 s, 60, 120, 240, then 300, half to all of each), until 30 minutes after the occurrence or its next occurrence is due, whatever `max_retries` allows; deferred starts don't use up retries. Off, such a startup fails `launch_failed` as before and the host isn't asked about the runner. Needs `automations_v2`. Safe while older schedulers share the database: an older database scheduler claims a deferred run on its next poll, as it does any retry, and either cancels it once it is past `max_retries` or starts it, so the occurrence ends as it does without the feature and never runs twice. Turning it off stops new deferrals; one already waiting still starts. Until a deployment names it, it takes `serving_capacity`'s value. Server-only; not exposed to the frontend. |
| `timer_identity_retries` | Off | Server | 0.34.0 | When the database scheduler can't act as a one-time (`COUNT=1`) timer's owner for a reason other than revocation, the firing is recorded `skipped` (`owner_identity_unavailable`) and the timer is due again on the same host after a jittered wait (30 s, 60, 120, 240, then 300, half to all of each, growing with how late the timer is), until a try would land 30 minutes after it was due. Each try is one identity attempt, one write that rearms the timer and one claim on a later poll, so a timer fires at most 16 times, 9 at the longest waits. Off, such a firing fails `owner_identity_unavailable` as before, including a timer an earlier deferral left waiting; turning it off stops new deferrals and a waiting one still fires. A repeating timer, a revoked owner and other tasks are unchanged. Safe while older schedulers share the database: an older scheduler fires a rearmed timer as it does any due timer, and fails it as before if the owner still can't be acted for. Server-only; not exposed to the frontend. |
| `automation_overlap_mode` | Off | Server | 0.27.0 | Lets automations save an `overlap_mode` other than `allow`, and lists the accepted modes in `scheduled_task_overlap_modes`, which shows **Overlapping runs** in the automation dialog. Needs `automations_v2`. Roll out in two steps: upgrade every scheduler process that polls the shared database, then enable it; an older database scheduler starts every occurrence. Turning it off refuses a new mode other than `allow` and hides the control; automations that already have one keep following it until it is set back to `allow`. Server-only; not exposed to the frontend. |
| `automation_overlap_queue` | Off | Server | 0.27.0 | Lets automations save the `queue` `overlap_mode`, and adds it to `scheduled_task_overlap_modes`, which shows **Queue it** under **Overlapping runs** in the automation dialog. Needs `automations_v2` and `automation_overlap_mode`. Roll out in two steps: upgrade every scheduler process that polls the shared database, then enable it; a database scheduler from before queuing starts a queued run at once. Turning it off refuses new `queue` settings and hides the option; automations that already queue keep queuing until the mode is changed. Server-only; not exposed to the frontend. |
| `automation_policies` | Off | Server | 0.33.0 | Lets automations save `policies`, which every session a run starts is given before its prompt is sent, and so are the sessions those sessions launch. Advertises `scheduled_task_policies`, which shows **Policies** in the automation dialog. There a new automation starts with the policies the registry marks as defaults, which its owner can remove; the server adds none to an automation created through the API. Read at each save, run and launch. Servers that have it are safe in any on/off mix: off, they do no policy read or write at run start or launch (an update that clears an automation's policies still takes them off the session it continues), and an automation that has policies fails its runs (`automation_policies_disabled`) and its sessions cannot launch others, until it is back on or its policies are cleared. A build without it starts those sessions without the policies. One from before the `policies` migration cannot start against a database that has it, but one that has the migration and not this feature can, and so can an older process that was already running: turn the feature on once every server and scheduler sharing the database has it, and clear or pause automations with policies before rolling back to a build without it. |
| `automation_run_history_chart` | Off | Web | 0.27.0 | Shows a chart above the Runs list on an automation's page: its runs per day stacked by outcome, with the run count and success rate, over the last 7 days, 4 weeks or 3 months. `GET /v1/scheduled-tasks/{id}/run-stats`, which supplies the counts, is served whether or not this is on. Enable it once every server is upgraded: an older server answers that request with 404, and the page then shows the Runs list without the chart. |
| `automation_random_minute` | On | Web | 0.34.0 | A new automation that the web form opens without a schedule starts every day at 9 at a random minute from 0 to 59, drawn once per draft after `/v1/info` settles, so automations left at the default don't all start at the same moment. The time field and schedule summary show it, and a time the user enters is saved as entered. A saved automation being edited, a schedule the form opens with and a trigger's polling rule keep their own minute. Append `-automation_random_minute` to start new automations at 9:00 instead. The form reads it from `/v1/info`, so against a server that doesn't report it, new automations start at 9:00 too. |
| `usage_page` | Off | Web | 0.11.0 | Exposes the web Usage route, sidebar navigation, timeline, and cost breakdown details. The existing `GET /v1/usage` CLI API remains available while off. |
| `harness_install` | Off | Onboarding | 0.11.0 | Allows the web UI to install or configure supported harnesses on a connected host. |
| `canvas` | Off | Web | 0.15.0 | Exposes the web Canvas route (`/canvas`) and its sidebar navigation: top-level sessions as draggable cards, one canvas per project. |
| `space_owner_cache` | Off | Server | 0.27.0 | Owner-side space cache: the owning process serves space data from memory and requests carry a routing key. Caching also needs an ownership provider that attests to the write fence (`writers_fenced()`); the OSS default attests only with `owner_cache_single_process`. Requires one owner per space; see Spaces rollout below. Off or unattested keeps every space request uncached. On a store that runs the write fence (the local store; not yet the Databricks volume store), every space write with the flag on, also unattested, runs under its admission deadline and the ownership fence, so a write past its deadline (20 s by default) is refused with a retryable 503 (`WRITE_DEADLINE`). With it on and explicit publication coverage (`writers_publish()`), `WS /v1/spaces/{id}/updates` pushes committed changes: each socket has a 30 s heartbeat (which also re-reads the flag, so sockets close within one heartbeat of it turning off) and a lifetime of ten minutes by default plus up to one minute of jitter (`OMNIGENT_SPACES_SOCKET_LIFETIME_SECONDS`, a finite positive number of seconds), waits for readiness on events rather than polling, and each grant revoke re-checks once each distinct viewer watching that space (their account registrations read at most 500 to a statement, then one access check per viewer through the permission provider). A process keeps at most 256 space logs and, separately, 256 viewer logs (one per distinct viewer of each watched space), together at most about 430 MiB of change entries (with the owner cache's 2 GiB, about 2.4 GiB per enabled process at worst); a socket that would need one past either is refused with 4429 and its page keeps polling. So at most 256 distinct (space, viewer) pairs are watched per process: the 257th is refused even while its space has room for more sockets, and raising the per-space socket bound does not raise that ceiling. Account and OIDC credentials are checked before each snapshot or change frame. Custom providers use polling. Keep publication coverage withdrawn during mixed-version deployment. Server-only; not exposed to the frontend. |
| `sidebar_grouping_ui` | On | Web | 0.23.0 | Adds Grouping, Ordering and Show options to the sidebar filter menu, moves that menu to the Projects header, splits Shared sessions into their own section, lets a Status or Updated grouping replace the Projects, Shared and Sessions sections, and expands the session tooltip with Repo, PR and Created by. Append `-sidebar_grouping_ui` to restore the previous sidebar until the flag is removed in 0.23.0. |
| `grid_sessions_display_ui` | On | Web | 0.25.0 | Lets desktop users drag sidebar sessions into a conversation to build a local grid of up to four live chats at `/grid/<id>`, saved only in this browser. Append `-grid_sessions_display_ui` to hide grids until the flag is removed in 0.25.0. |
| `workspace_content_search` | On | Web | 0.25.0 | Adds the Workspace panel's Content search tab, the mobile Content search drawer, the Cmd/Ctrl+Shift+F shortcut and the session content-search route. Append `-workspace_content_search` to hide them until the flag is removed in 0.25.0. |
| `sidebar_windowed_rows` | On | Web | 0.29.0 | Mounts only the sidebar session rows near the viewport, plus any row that is focused, has an open menu, or is being dragged, so long session lists stay responsive. A project folder that pages its rows with Show more keeps them mounted. Append `-sidebar_windowed_rows` to mount every loaded row until the flag is removed in 0.29.0. |
| `sidebar_owner_filter_all_default` | Off | Web | 0.33.0 | Defaults Owner to All instead of Mine when no choice is saved. All loads shared projects without polling. With an older server the default stays Mine. |
| `workflows` | On | Server | 0.25.0 | Gates saved workflows, session journals, workflow run steps, workflow UI and the `sys_workflow_*` / `sys_journal_*` tools. Append `-workflows` to disable them. Runners use the server's flag for tool discovery. The server refuses direct API and tool calls while off. |
| `session_overview` | Off | Web | 0.25.0 | On desktop, moves the session cost and per-model token usage from Agent info into a sidebar beside chat, toggled by a header cost chip. Wide windows with the workspace collapsed dock it open; narrower windows open it over chat. Mobile, and the flag off, keep cost in Agent info. |
| `side_chat_anchors` | Off | Web | 0.29.0 | Adds **Side chat from here** to a response's hover actions, which starts a side chat whose copied history ends at that response, and shows a "1 side chat" / "N side chats" link under each response a side chat was forked from. Server-side, a side chat started from a response always records it; the flag only controls whether the web app shows the action and the link. |
| `project_kanban` | On | Web | 0.27.0 | Clicking a sidebar project row expands it and opens the project home (`/projects/<name>`); only its chevron collapses it. The page shows the project's sessions in status columns, and its header's New session button floats the composer over the bottom of the board; dragging a card between Unread and Done marks it read or unread. Off keeps the row a collapse toggle. |
| `vega_lite_charts` | Off | Web | 0.27.0 | Draws fenced `vega-lite` blocks in assistant messages, and `.vl.json` / `.vega-lite.json` files in the file viewer, as interactive charts in the app theme with tooltips and PNG/SVG downloads. Specs use inline data only (no URL, image, link or CSS `url(...)` loads), expressions run in Vega's interpreter, charts can't bind inputs or listen to events outside themselves, specs over 1,000,000 characters or with oversized sequences show their source instead, and `sequence()`, `pad()`, `format()` and the time sequences are capped while drawing. Off shows the spec as code and the file as JSON. |
| `project_repository_creation` | On | Web | 0.25.0 | Adds **Run on** and a **Folder / Repository** choice to New project. On a connected host, Repository clones a URL and optional branch into a new folder before saving the project; on a sandbox provider, the project saves the repository for new sessions. Hosts without clone support are told to update. Append `-project_repository_creation` to keep the folder-only dialog. Servers that don't advertise the feature also keep it folder-only. |
| `workspace_api_server_access` | Off | Server | 0.27.0 | Serves the workspace API (`omnigent.api.workspace.v1alpha1`) at `/v1/sessions/{id}/workspace/{service}/{method}` over Connect, gRPC-Web and gRPC, answered by the session's host over its tunnel. Same read access as the file routes; unconfined sessions only. The web app reads files through it when on. See `docs/workspace-fast-track.md`. |
| `workspace_direct_access` | Off | Server | 0.27.0 | Lets a session's owner read its workspace straight from the host's local socket with a short-lived token the server issues (`POST /v1/sessions/{id}/workspace/direct-access`). Server-side only: every host with `omnigent[workspace-api]` opens the socket, and this flag decides whether the server issues tokens for it. Unconfined sessions only. The desktop app reads files this way when on. See `docs/workspace-fast-track.md`. |
| `spaces` | Off | Server | 0.27.0 | Gates spaces: the `/v1/spaces` routes, their sharing routes, the web UI and the `sys_space_*` agent tools. The server must also have a space store (`omnigent server` keeps them under `<data_dir>/spaces`, or the config file's `space_location`). Runners keep the tools only when the server says spaces are on. See [Spaces](SPACES.md). |
| `space_sharing` | On | Server | 0.33.0 | Sharing spaces and their templates with people and groups. Append `-space_sharing` to turn it off: `PUT /v1/spaces/{id}/permissions` is then refused and `/v1/info` reports `space_sharing` and `space_template_links` false, so no Share control or template link is offered. Existing grants keep working, owners can still list and revoke them through the API, and owners still create and use their own templates. Needs `spaces`. |
| `quick_pick_palette` | Off | Web | 0.24.0 | Runs ⌘K and the session switcher on the QuickPick list: the same sessions, message matches and commands, with fuzzy-ranked commands, highlighted matches and Page Up/Down. Off keeps the current palette. |
| `floating_composer` | Off | Web | 0.27.0 | Serves `/compose/floating` in the desktop app: a floating New Agent panel with New Chat's composer, offering the online hosts, this Mac and new sandboxes (offline hosts stay in the main window), which starts the session, opens it in a main window and sends the first message. The macOS app opens it with Shift+Cmd+Space once the shell change that registers the shortcut lands. Off leaves `/compose/floating` not found. |
| `factory_home_ideas` | Off | Web | 0.29.0 | Shows "Build your Agent Factory" and its starter cards on the New session homepage for people with Factory available. A card only fills the composer with a prompt for an ordinary chat, so the section stays hidden until the cards start a Factory project setup. Off hides the section; the greeting and composer are unchanged. |
| `workspace_sidebar_v2` | Off | Web | 0.26.0 | Shows the workspace sidebar as browser-like tabs: a New Tab page, Files with a file tree and editor, Changes with the working-copy review, and each pull request as its own page, with Back and Forward. In the desktop app and desktop browsers at any width, and in split views; a narrow window shows the tabs in its Workspace drawer. Touch clients (the iOS and Android apps, and phone or tablet browsers) keep the current drawers. Off keeps the current sidebar. |
| `shared_session_updates_socket` | Off | Web | 0.28.0 | A browser's tabs on one server, signed in as one user, share a single `/v1/sessions/updates` WebSocket: one tab holds it and relays the server's frames to the others. Off, every tab opens its own. A tab also keeps its own where the browser lacks Web Locks or BroadcastChannel, when the tab holding the shared socket stops answering, or when the tabs' sessions exceed the server's 500-id watch limit. Append `-shared_session_updates_socket` and reload the tabs to go back to one socket each. |
| `pull_requests_v2` | Off | Web | 0.29.0 | Groundwork, with nothing visible yet: the new pull request page and list for the tabs sidebar (`workspace_sidebar_v2`). Nothing shows them yet, so turning it on changes nothing until they land. It doesn't follow `workspace_sidebar_v2`; name it in `OMNIGENT_FEATURES` to turn it on. |
| `pull_request_open_in_omnigent` | Follows `pull_requests_v2` | Web | 0.29.0 | Where a plain click on a pull request link opens while its device setting, Settings › General › Links › Open pull requests in, is Automatic: on, in its own tab of the chat's workspace sidebar; off, on its code host. Choosing Omnigent or GitHub there overrides it on that device. Until a deployment names it, it takes `pull_requests_v2`'s value; `-pull_request_open_in_omnigent` in `OMNIGENT_FEATURES` turns Automatic back to the code host. |
| `pull_request_metadata_sdk` | Off | Web | 0.36.0 | One catalog per browser of pull request list fields (title, state, reviewers, labels, CI, diff size), kept in IndexedDB per server and viewer. Hosts revalidate it only where they list `pull_request_metadata.revalidate.v1`, and cold-fill it only where they list `pull_request_metadata.cold_fill.v1`. It applies only where `pull_requests_v2` shows. On a session whose host lists either mode, the Pull Requests list's rows and stats and chat's PR links and hover cards read the catalog: rows paint from IndexedDB at once, and per-row `GetPullRequest` reads and the links' `LookupPullRequest` lookups give way to batched `GetPullRequestListStats` calls, at most 25 pull requests each and 6 calls a minute per reader. On its own, a shown open pull request is confirmed every 15 minutes (drafts every 30) with a conditional REST read, pending CI from 3 minutes doubling to 15, and settled CI with GraphQL only when the head or base moved or 30 minutes after its last read. Closed and merged ones wait for the user; in a tab nobody has used for 3 minutes, pending CI is checked every 15 minutes and other open rows hourly. Review states are read once, then again when a confirmation shows the pull request updated or its requested reviewers changed, and at least hourly. A hidden tab, or a window unfocused for 2 minutes, reads nothing. A row's Convert to draft and Ready for review record their answer into it. Other surfaces, and sessions whose host lists neither mode, read as before. While off, and wherever the new pull request design doesn't show, the browser runs one `indexedDB.deleteDatabase` per page load. That deletes the `omnigent-pr-metadata` database, which holds **every server's catalog on this origin**, not only this server's, and every tab's open connection to it closes. Like the saved session list, it keeps nothing on the device where the host turns `persistSessionList` off. |
| `factory` | Off | Server | 0.30.0 | Groundwork for Factory projects (ticket boards, sharing and the project Lead), with nothing visible yet. The whole feature is beta, so this one flag covers its beta storage and views too. Evaluated per request: an embedded deployment can override `enabled(Feature.FACTORY)` for each caller, and background work evaluates it in the project owner's scope (`app.state.factory_enabled_for(owner)`). Turn it on with `OMNIGENT_FEATURES=factory`. |
| `chrome_browser` | Off | Server | 0.28.0 | A workspace Chrome browser tab that shows a Chrome running on the session's host as a live picture the session's owner can click and type in. The host's runner must also be given that Chrome's DevTools address; see `docs/chrome-browser.md`. It also serves `GET`/`PUT /v1/sessions/{id}/resources/chrome_browser/desktop`, which binds a session to one of its owner's desktop devices for the desktop app's Mac Chrome; only the session's owner may call it, with no admin bypass, and it answers 404 while off. With it on, `browser/action_claim` also takes `{"executor": "mac_chrome", "device_id": ...}`: the session owner's bound desktop may run an agent's action in their Mac's Chrome when the session's own runner marked it `mac_chrome_eligible` and nobody else can post into the session. That means no one else can add input to it now (no commenter, editor, public edit, project share or shared side-chat source; at most 50 grants read, more treated as shared), and no one else ever did: any write to the session by someone with comment or edit access who isn't its owner, admins included, whatever the route or event type (marked when the route's own authorization accepts the write, before it stores anything, so a refused write never marks; the owner's own writes cost no query), a runner-attributed author who isn't the owner, a peer message from a session that couldn't drive Mac Chrome itself, a writable terminal attach by a non-owner, launch by such a session, or a child created by such a session or by someone other than the tree's owner marks the session and the root of its session tree for good, so the whole tree, any fork of a session in it, and any fork made by someone other than the tree's owner keep the embedded browser (`omnigent.chrome_browser.foreign_input`; matched on the routed path, so mount prefixes don't matter). Both are checked when the action is issued and again before the claim, and otherwise the embedded browser runs it, and gets a 750 ms head start over embedded-browser claims, which it ends at once by declining (`"decline": true`) or being refused. For such an action `browser/action_request` reuses the session row its authorization read for the binding and the runner check, adding only the runner's grant read; off, the stamp is ignored and the request runs exactly the SQL of an unstamped one. A runner stamps a desktop browser action only while this flag is on and host Chrome routing isn't taken. It learns the flag from `/v1/info` once, then from the server's own `chrome_browser` answer on each turn message and session start, so a live flip reaches it at its next turn with no polling. Roll every server replica onto this version before turning the flag on: older replicas sharing the database don't protect the binding label from client writes. Mac Chrome also needs the session tree's root to carry `omnigent.chrome_browser.provenance_tracked.v2`, stamped only on top-level sessions created while this flag is on (forks copy it from their source's root), so sessions from before the flag was turned on keep the embedded browser. Marks follow that stamp, not this flag: input to a stamped tree is marked even while the flag is off or reads off for the writer, so it can be turned off and on again, and an unstamped tree marks nothing. While it is off, a peer message into a stamped tree marks it without checking the sending session, so the off path reads none of its grants. Only the session's owner sees an action's `bound_device` on the stream. The stamp moved to a `.v2` key, so a stamp clients forged under the first key, which older servers let them write, no longer counts; every label under `omnigent.chrome_browser.` is reserved from clients, and sessions stamped under the first key keep the embedded browser (start a new session for Mac Chrome). What remains is a `.v2` label written through a replica without this version, so don't deploy the version before it alone. |
| `chrome_browser_agent_tools` | Off | Server | 0.30.0 | With `chrome_browser` on and the session's host owning its Chrome, agents' `browser_*` tools drive that Chrome instead of the desktop app's embedded browser, held to the desktop's agent navigation policy; see `docs/chrome-browser.md`. Off, they stay on the desktop path. Stays off by default until host Chrome gets a network-level egress proxy (#17133). Not needed for the desktop app's Mac Chrome, which `chrome_browser` alone gates. |
| `terminal_theme_colors` | Off | Web | 0.30.0 | Terminal panes (the session terminal, split panes and terminal-styled shell output in chat) take their background, text, border and selection colors from the active theme, custom themes included, in the appearance the terminal theme setting picks, and update when the theme or a custom theme's colors change, without reconnecting. Off keeps the fixed terminal palette. The cursor and ANSI colors are the same either way. Overridable per browser from ⌘K → **Override UI feature flag…**. |
| `inbox_subagent_read_only` | Off | Web | 0.33.0 | In the Inbox, an approval mirrored up from a sub-agent reads that sub-agent's session: one `GET /v1/sessions/{id}` per sub-agent, deduplicated and shared with the chat's session cache, and kept for the page's lifetime. Until it loads, and while the sub-agent is closed or a Claude Code sub-agent, the card offers no answer. Off, the Inbox reads no sub-agent sessions and answers a mirrored approval as the session it's listed under allows. The Inbox reads the flag as it renders, so a change applies once the page next reads `/v1/info`. |
| `comparison_patch_diffs` | On | Web | 0.33.0 | The Changes review in the tabs sidebar (`workspace_sidebar_v2`) diffs a listed comparison whose two sides are commits (a working copy from its snapshot, or a revision range) from one patch the host writes, `ReadComparisonPatch`, read page by page once per comparison. It reads a file's two texts whole only to expand unchanged lines or for the rich Markdown view. With whitespace hidden, both texts are read and diffed as before. Read at each file load and before each later page of a patch, so turning it off takes effect at the next one, and a patch being read stops at its next page. Off, or with a host that doesn't serve the patch, each file's two texts are read whole and diffed in the browser, as before. Append `-comparison_patch_diffs` to turn it off; overridable per browser from ⌘K → **Override UI feature flag…**. |
| `github_read_budget` | On | Server | 0.33.0 | Spends less of the host's GitHub API budget on pull request reads. The server stamps its current value on every GitHub request it forwards to a runner or host (a `github_read_budget` request parameter, and a field of the workspace call frame), and the runner or host reads that stamp for that request, so turning it off takes effect at the next request without restarting either. Work no request started, such as an agent's tool call or a background title lookup, follows the last stamp the runner or host received, and is on before its first. A request with no stamp, from an older server, counts as on, so a server too old to stamp can't turn it off. While on, a read whose own answer is a rate limit, from GitHub (a 403 or 429 rate limit, or a GraphQL `RATE_LIMITED` error) or from a rate-limiting `gh` wrapper (exit 75), says so: the info read reports `rate_limited` (kind, host, and `until` only when the wrapper named a wait), and review conversations, changed files and diffs say GitHub is rate limiting. A token check whose error names a rate limit counts as no answer rather than a sign-out. On the new pull request page, the page keeps the PR it showed and says when reads resume, or that they resume shortly; a sign-in GitHub refused still replaces it. Every read still runs, and polls keep their pacing. A pull request's conversation (latest comments and timeline) is read again only once its `updatedAt` moves, or 5 minutes after the read it reuses, so reactions and comment edits can take that long to show. The open pull request in a session that tracks its PRs is polled every 2 minutes instead of 10 s, or every 10 s where the user picked Faster under Settings › General › Open pull request refresh (stored per browser). While its checks run, the poll keeps its 5 s fast phase after a push or a check change, and its slower phase runs 4 times slower in an idle window. The panel's polls pause in a window unfocused for 2 minutes and run 4 times slower in one nobody has used for 3 minutes. Review threads poll every 30 s on the old page instead of 10 s. On the new page they're read again when the details show the PR's `updatedAt` moved, once on focus when their last read is over 30 s old, and otherwise every 5 minutes, paced the same way. The panel's lookup of the branch's pull request stops polling once it has found one, until a refresh. Off, reads run exactly as before. Append `-github_read_budget` to turn it off; the web follows the server's value, as the runner and host do, so there is no per-browser override. Not the desktop shell's own `github-read-budget` setting (`web/src/lib/githubReadBudget.ts`), a separate switch. |
| `github_etag_reads` | Off | Server | 0.34.0 | Before the runner or host reads an open pull request's details with GraphQL (`gh pr view`), it asks GitHub's REST API, with each URL's last `ETag` in `If-None-Match`, whether the PR's issue (`issues/<n>`), its head commit's check runs (each page of `commits/<sha>/check-runs`) and its combined status (`commits/<sha>/status`) changed. GitHub doesn't count a 304 against the rate limit. When all answer 304 within 120 s of the read they were kept with, that read answers; any change, failure or rate limit reads as before. The first page of a PR's review threads works the same way, probing the PR's issue and its review comments (`pulls/<n>/comments`, most recently updated first) and reusing a page under 60 s old; later pages always read. Kept reads are in memory, at most 256, one per PR, account (a token digest, never the token) and kind of read. The host's own changes to a PR drop them. Needs `github_read_budget` on. The server stamps it beside `github_read_budget` (a `github_etag_reads` request parameter and workspace call frame field); a request with no stamp, from an older server, counts as off, and a request stamped off drops every kept read. Append `github_etag_reads` to turn it on. |
| `claude_osc_status` | On | Runner | 0.20.0 | Uses Claude OSC 7501 reports for working status, with legacy file/pane fallback. Set on the host/runner; applies to newly launched Claude-native terminals after restart. Not exposed in `/v1/info`. |
| `claude_empty_stdin_shell` | Off | Runner | 0.33.0 | Gives Bash commands empty stdin in automatically created Claude-native terminals. Read from the current runner environment at every launch; changes apply to the next terminal launch, and existing terminals keep their selection. Off keeps the normal shell without wrapper settings reads. Not exposed in `/v1/info`. |
| `import_progress` | Off | Server | 0.34.0 | Local session imports from a host ask it for progress: a heartbeat every 10 s and a progress frame before each session, which the server streams as `{"event": "progress", "done", "total"}` lines, so the import shows how far it got and a silent host is noticed sooner. Read on each import request and as the host's frames arrive; turning it off sends the host `host.import_local_progress_stop`, which ends that import's heartbeats and its progress lines. Off, a host sends neither, and the stream has no progress lines. Server-only; not exposed to the frontend. |
| `import_concurrent_saves` | Off | Server | 0.34.0 | Lets a local session import save up to the deployment's `import_save_concurrency` sessions at once, within an estimated memory bound (`create_app(import_save_concurrency=...)`, clamped to 1..32). Off, sessions save one at a time whatever is configured. Turning it off admits no new overlapping save while saves already running finish. Server-only; not exposed to the frontend. |
| `import_skip_known` | Off | Server | 0.34.0 | A re-run of an interrupted local import probes the sessions it remembers against the store, at most 200 `LIMIT 1` probes, and a host that advertises `import_skip_known` leaves the ones still recorded unread. Off, the re-run reads every session and the server dedupes them, and the store is not probed for remembered ids. Server-only; not exposed to the frontend. |
| `kms_envelope_writes` | Off | Server | 0.32.0 | Allows one `kms:GenerateDataKey` request per credential write over 4096 serialized bytes. Off rejects those writes before calling KMS. Reads do not depend on the flag. Server-only; see [rollout and rollback](#kms-envelope-writes). |
| `bounded_store_reads` | Off | Server | 0.34.0 | Switches conversation-store reads to bounded, index-ordered SQL statements (keyset pages, chunked `IN` lists, and index-ordered `LIMIT` scans) so each statement examines `O(limit)` rows. Read live at the point of use with no caching; turning it off immediately restores the previous SQL statements with no extra reads or background work. Safe in a mixed fleet of servers on older and newer code because schema and read results stay compatible. Server-only; not exposed to the frontend. |
| `comment_sharing` | Off | Sharing | 0.28.0 | Allows granting the comment-only session level (read plus writing your own review comments; no editing or messaging the agent). Off, no server writes level 5: the share route refuses it and continuations drop copied Commenter grants. Existing Commenter grants are still read and enforced. Reported as `/v1/info` `comment_sharing_enabled`; `create_app(comment_sharing=...)` overrides it with a bool, or with a callable read on each use. Leave it unset until every serving and rollback build ranks levels; see [comment sharing](#comment-sharing). |
| `terminal_rewind_continuation` | Off | Server | 0.34.0 | Claude Code's own `/rewind` in a native terminal moves the session to a fork that continues it. A fork request with `continuation` reads at most 100 grants and counts at most 10001 history rows, then copies the grants before the fork is returned; over either limit it is refused with a 400. Read live on each fork request, before any of that work, and reported to runners as `session_fork_continuation` in `GET /v1/info`; off, the server refuses the field and a terminal rewind keeps today's behavior (the chat is not moved). Safe in a mixed fleet: an older server rejects the field and an older runner never sends it. Server-only; not exposed to the frontend. |
| `family_relative_file_reads` | Off | Server | 0.34.0 | Shows a chat image cited by a relative path that the session's own workspace and nested worktrees don't have, when exactly one same-host family member's workspace has it. After those lookups miss, the web app sends one `GET …/filesystem/{path}?scope=family`; the server reads the family once (routing labels only), then, in order, checks the caller's access to each of up to 16 candidate members (one session read each, with all its labels, as any per-session request makes) and makes one single-file runner read for each it may browse. Zero copies, two copies, or more than 16 candidates return 404. Read live on each request, before any lookup. Off, the web app sends no such read and the server refuses a relative family path with 400 without any store or runner read, as before; absolute family paths are served either way. Safe in a mixed fleet: an older server answers 400 and the image stays a filename chip, and runners serve these reads through their existing filesystem endpoint. |

At the review release, each flag must be removed by making the feature
unconditional, removing the feature, or moving a genuinely permanent operator
policy into normal server configuration.

Runner features use the same defaults and overrides, resolved once at resource-registry
startup. The host forwards `OMNIGENT_FEATURES` to its runners, including through
the CLI's background daemon. Changing a remote server's environment alone does
not change a separate host's runners. Restart the host and affected runners
after changing their feature set; existing terminals keep their launch
configuration. See the [native-harness feature map](../feature-map/native-harnesses.md#driving-it-with-the-repro-environment)
for Claude working-status acceptance and kill-switch verification.

## Comment sharing

The comment-level migration, the servers that rank permission levels, and the
`comment_sharing` gate on new Commenter (level 5) grants ship in one release.
Servers before it compare levels as plain numbers and read a level-5 grant as
more than owner (4), so writes wait for a later step.

1. **Reader release:** leave `comment_sharing` out of `OMNIGENT_FEATURES`.
   Older servers reject unknown flag names, even with a minus sign. Upgrading
   applies the migration. From then on, builds without it refuse to start
   against the database (`omnigent/db/utils.py`), but replicas that started
   before the upgrade keep serving until they are replaced. While the flag is
   off no server writes level 5: the share route refuses it, a continuation
   drops copied Commenter grants, and the UI doesn't offer the level.
2. **Separate write rollout:** defer until every serving replica and the
   oldest rollback build for this database run the reader release or later.
   Then enable `comment_sharing`. The share route checks the serving flag
   provider on each grant. Servers with the flag off still read and enforce
   existing Commenter grants. Unlike a format a reader can't parse, an early
   flip doesn't fail closed: a pre-ranking replica still serving gives the
   Commenter edit, manage and owner access.
3. **Rollback:** disable writes or return to the reader release. Neither
   changes stored Commenter grants. To go back past the reader release, first
   disable writes and stop identity migrations
   (`omnigent debug migrate-accounts-to-oidc`), then run the migration's
   downgrade. It rewrites every level-5 grant as Read (1) and restores the old
   level constraint, which fails if a level-5 grant was moved in behind it.
   Older builds refuse to start until the downgrade has finished.

A Comment grant can read the session's workspace files without the owner's
file-sharing opt-in, as an Edit grant can, because commenting needs them. So
with `comment_sharing` on, an owner who grants Comment shares the workspace
files. The read-only sharing modes allow the comment level, so this holds in
those modes too. With the flag off, no new Comment grant is made, but a stored
one keeps this access until it is revoked.

A client that can show the comment level sends the request header
`X-Omnigent-Permission-Levels: comment`, or the query parameter
`omnigent_permission_levels=comment` on a WebSocket handshake, which can't set
headers. Session and permission responses to any other client report a
Commenter grant as Read (1), so its level checks don't read 5 as more than
owner. The server enforces the stored level either way.

## Rollout and rollback

`claude_empty_stdin_shell` is checked from the current runner process's
`OMNIGENT_FEATURES` at each auto-created Claude terminal launch, rather than from
its registry's startup snapshot. Enabling or disabling it affects the next
launch; existing terminals retain their chosen shell. Keep the new flag name out
of older process configurations, which reject unknown names. Enable it only for
upgraded runners; old runners and new runners with the flag off keep the prior
behavior. This adds no database work or shared-state format changes.

The OSS server uses the `sidebar_owner_filter_all_default` value from
`OMNIGENT_FEATURES` at startup. Restart the server after changing the environment.
No production caller in this repository passes a callable. An embedding deployment
can pass a callable to `create_app(sidebar_owner_filter_all_default=...)` for a
live value evaluated on each `GET /v1/info`. Errors turn the gate off. A boolean
sets a fixed override. Reload the page to apply a changed default. An explicit
owner choice still wins.

Nested agents are enabled by default. Set `OMNIGENT_FEATURES=-sibling_sessions`
to disable them. Both `features.sibling_sessions` and the `sibling_sessions`
capability in `/v1/info` report the same value. Embedded deployments can pass a
`FeatureFlags` subclass to `create_app(feature_flags=...)` and override
`enabled(Feature.SIBLING_SESSIONS)` with a per-request rollout-service read.
That reader must default to false when configuration or request context is
unavailable. The capability and creation authorization both evaluate it per
request, including worker-thread context propagation. UI capabilities refresh
after a page reload; stale clients are still refused by the server.

Disabling nested agents stops new sibling admission, without cancelling accepted
work or removing existing families. Keep shared-sandbox retention enabled: those
protections apply to any sessions sharing compute, regardless of the flag.
MCP child creation and ordinary user-created roots remain available. MCP
`same_host` and `managed` placements create private standalone sessions while
the flag is off. Disable `session_orchestration` separately to stop independent
MCP creation and peer messages.

1. Deploy an immutable image with `-feature_name` in `OMNIGENT_FEATURES` to
   explicitly disable the feature, including one that defaults on.
2. Remove that disable and add `feature_name` on one deployment, consistently
   across all replicas.
3. Verify `GET /v1/info`, then reload and exercise the gated UI.
4. Expand by deployment cohort.
5. Roll back with `-feature_name` and redeploy the same image. For runner
   features, apply the override to the host/runner environment, restart those
   processes, and launch fresh terminals.

With `automations_v2`, the built-in server entrypoints run claimed runs with the
built-in executor and own every host, which suits a single replica. A
multi-replica deployment passes its own host ownership through `create_app()`.

For `session_orchestration`, verify the server gate with an actual peer-message
or independent-create request; `/v1/info` does not advertise this backend flag.
The server override is authoritative even when a host/runner enables the feature.
The tools remain advertised while disabled. This kill switch does not cancel
accepted work or disable existing session reads, ordinary messages or child work.
Ownership, private-source ancestry and runner-binding checks always apply.
Legacy sessions without the scheduled-origin marker remain eligible; the default
change does not backfill old scheduling history. See the
[orchestration feature map](../feature-map/session-orchestration.md).

Before enabling `automations_v2`, deploy the schema and updated code to every server replica. Older servers cannot read `starting` runs or preserve their cleanup records when deleting tasks.

Even with the flag off, an interrupted deletion can leave a hidden task row for
cleanup. During a mixed-version deployment, older replicas can still show and
edit that row until all replicas are upgraded.

Before disabling `automations_v2`, stop new dispatch and let existing startups
finish or complete recovery, including any required resource cleanup. Disabling
the flag stops startup recovery and deleted-task sweeps; clearing scheduling
cursors does not resolve unfinished runs or remove their retained task rows.


## KMS envelope writes

1. **Reader release:** leave `kms_envelope_writes` out of `OMNIGENT_FEATURES`.
   Older servers reject unknown flag names, even with a minus sign. During this
   upgrade and rollback, writers keep the direct format and the 4096-byte cap.
2. **Separate write rollout:** defer until the oldest supported reader and
   rollback build for this database both support `kms-envelope-v1`. Grant
   `kms:GenerateDataKey` on the credential key and enable `kms_envelope_writes`.
   The cipher checks the serving flag provider on each oversized write. Servers
   with the flag off can read rows written by servers with it on.
3. **Rollback:** disable writes or return to the reader release. This does not
   convert stored envelopes. Pre-reader builds see those accounts as disconnected
   and are not rollback targets once envelopes exist. Oversized OAuth refreshes
   also need writes enabled; a provider that rotates tokens may require reconnect
   if the new grant cannot be saved.

## Spaces rollout

Ship clients that send the routing key first. Deploy with `space_owner_cache` off.
Route each space to one owner. Only set `owner_cache_single_process=True` when
one server has exclusive access to storage. For multiple processes, enable the
flag everywhere before attesting that every writer is fenced. Require propagation
within the five-minute warm-up and drain windows. Use a positive cache epoch.
Wait for legacy writes to finish and confirm all commits publish to the owning
process before enabling `writers_publish()`. Otherwise clients keep polling.

Before rollback withdraw publication coverage, allow at least one 30-second
heartbeat and verify sockets closed. Withdraw fence attestation before any
unfenced writes can start. Disable the flag and verify the cache epoch reaches
zero after the drain. During the drain requests use storage and owner routing
and fencing still apply. Advance the epoch before re-attesting so a process
that missed the withdrawal cannot serve an earlier generation.
