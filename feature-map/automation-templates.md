# Automation templates

Automations has Your automations and Templates tabs. The template gallery is
also previewed below Your automations, including when automations already exist.
Selecting a template opens the creation modal with its integration settings ready
to customize.

## Sub-features

- `views`: tabs separate existing automations from the template gallery;
  switching preserves the list's search and state filter.
- `navigation`: Templates is linkable and survives refresh and browser back;
  old template-page links open the Templates tab.
- `preview`: empty and populated lists show suggested automations in the All
  filter with no search; searches and Active/Paused filters hide the preview.
- `create`: New automation opens with Trigger type set to Schedule. Choose
  Jira, Slack, GitHub, Linear, PagerDuty, or Google Calendar in the same form to configure matching
  items; each option shows the service's logo (a clock for Schedule), as do the
  gallery items. Gallery items preselect their integration. Switching types preserves each
  draft until the dialog closes, including the schedule and any custom prompt edits.
- `first-pass-review`: the **First-pass reviews** card opens the GitHub form on **Review
  requested from me** with its name and instructions filled in, so only the repository is
  missing. Each request starts a session that reviews the pull request, posts nothing, and
  asks what to post.
- `omnigent-events`: with the `session_triggers` feature on,
  Trigger type also offers **Omnigent events** (a lightning icon). It hides the
  schedule and shows session and Factory ticket events to pick, an optional
  title filter, and whether the automation's own sessions count; Save needs at
  least one event. It saves `trigger_config` with no `rrule` and starts on
  Continue one session. Editing such an automation reopens on its events and keeps
  filters set outside the form, such as `agent_ids`, listing them by name, and
  events this client doesn't offer. Its list row, its page and a workflow's
  automations list read "Runs on <events>" with no next run. On a sandbox, Save
  needs Continue one session.
- `factory-intake`: open a Factory project's **Connections**, choose **Open**
  for Jira, Linear, GitHub or PagerDuty, then **Set up automation** on its provider
  page. Owners with source capabilities get the project and initial stage filled in;
  without a stage the button is disabled with a reason. **Account settings** opens
  the provider's available personal settings. Readers get no setup controls.
  A generated title follows the provider; a custom title carries into new provider
  drafts, and a revisited provider restores its draft's title. Instructions
  ask for a bounded, best-effort search by source key/title and matching output
  links before commenting on an existing ticket or creating one with `external_ref`.
  They forbid source-status changes and source comments from the task session.
  The automation posts its session link only after explicit opt-in; presets save
  an explicit off in their trigger header on Factory servers, which support those
  headers. Ordinary template defaults are unchanged.
- `scope`: **equals** matches one project, channel, repository, team, service, or calendar.
  Choose **in** for a comma-separated list. Equals rejects lists without losing
  the entered values. PagerDuty also offers **contains**, matching every service
  whose name contains one piece of text; it rejects lists the same way. Slack can watch a channel, direct messages from listed
  senders, or the one group DM with exactly the listed people (two or more; no
  operator). A pink `#` or `@` precedes the input, and pasted prefixes are stripped.
  Switching between channel and people events clears the scope; DMs hide Author.
- `change-events`: GitHub **Review requested from [reviewer]** (me, a username, or
  `org/team`; required) fires on each request or re-request on open, non-draft pull
  requests, and Jira **Assignee changed to [assignee]** (empty means anyone) fires on
  each assignment. Both skip changes made before the automation existed (a "Watching
  since" line, kept in every reply, bounds the search overlap), show their own
  help text, and hide the Assignee condition; review requests start with link-back off.
  Pull request opened gains an optional Reviewer filter with a hint that it only sees
  reviewers requested before the first check after opening.
- `pr-comments`: GitHub **New pull request comment** fires on new conversation
  comments, line comments and reviews with a comment on matching pull requests. The
  new comments one check finds on a pull request go to one session titled
  `GitHub owner/repo#12 comments <newest comment time>`. It skips comments from before
  the automation existed and comments ending with "Sent with Omnigent". It adds a
  **Commenter** condition (equals or doesn't equal; `me` is the owner) and starts
  with link-back off.
- `google-calendar`: Google Calendar reads "Invite received on calendar primary", with no
  operator and the first condition row opening "where". **Meeting ended** fires once per
  occurrence and skips all-day, declined and earlier meetings. Calendars are typed by name
  or ID. Conditions: Title, Organizer, Attendees, External attendees (no value) and Event
  is about. Link-back starts off. The logo is in Google Calendar's brand colors.
- `jira-custom-field`: Jira's **Add condition → Custom field** row shows a field-name
  input (a Jira field name or a `cf[10010]` ID) before the operator, which is equals,
  doesn't equal, is empty, or is set. Create stays disabled and the incomplete-condition
  hint shows until the row has a name, even for is empty and is set.
- `link-posting`: a checkbox below the trigger controls posting the session link
  back to Jira, Slack, GitHub, Linear, PagerDuty (as an incident note), or Google
  Calendar (in the event description). Sessions start whether it is checked or not.
- `slack-thread-replies`: Slack **Message posted in a channel** triggers also send
  later replies in a handled message's thread to the session that handled it. The
  session must reply to each reply marked as mentioning the Omnigent bot; for other
  replies it may respond when asked or needed, not for acknowledgements or
  conversation between people. The manager recognizes the bot by name: it checks
  mentioned users with `users.info` and treats a bot named `omni` or `Omnigent`
  (ignoring case) as the Omnigent bot, saving the verified IDs for later runs, and
  plain `@omni` or `@Omnigent` text also counts; it marks replies before truncating
  text. A mention whose lookup fails is marked unknown, and the reply is still
  forwarded for the non-mention judgment. Factory followed threads use the same rule,
  while Factory's top-level messages still need the exact canonical bot mention. No
  reply starts a session, and the form has no control
  for it. Saving an existing form-based trigger again picks up the rule. Threads are
  followed for 24 hours after their latest reply, at most 10 at a time; DM and group
  DM triggers don't follow threads.
- `task-session`: when creating a trigger, Advanced shows **Start a new session for
  each match**, on by default. Turning it off sends every match to one task session,
  titled after the automation and started on the first match; later matches arrive
  there as messages from the polling session. The instructions field becomes
  Instructions for the task session, and Advanced's summary shows One task session.
  The choice is saved in the prompt, survives switching integrations, and isn't
  offered on edit. Archiving the task session makes the next match start a new one.
  With a workflow chosen, One task session is disabled, since each match runs the
  workflow in a new session. Saving a workflow trigger that used one task session
  from the trigger form switches it to a session for each match; one that opens as
  its prompt text can't be saved until the workflow is removed.
- `prompt-editing`: the rendered template prompt is never shown or editable; there is
  no System prompt, Preview prompt, or Edit as prompt. A trigger saves its form state
  as a one-line `<!-- omnigent-trigger v1 {...} -->` header above the rendered prompt.
  Edit automation reads that header and reopens the trigger form with its scope,
  conditions, instructions, link-back and worker settings; saving re-renders the
  prompt from the form. The server strips the header before the message reaches the
  model. The header carries a fingerprint of its fields and the prompt below it; if
  either was changed outside the form (for example through the REST API), Edit and the
  detail page ignore the header and show the full prompt as one editable field, and
  saving keeps that text. Triggers saved before headers open as their Instructions only, with the
  template text kept hidden and unchanged on save; prompts that can't be split stay
  one editable Instructions field (Prompt on the detail page). For a recognized trigger
  creation call, **Harness for matching sessions**, Model, Effort, and Permissions
  update future worker instructions without rebinding the polling session.
  Permissions offers only modes that keep approval, and only on servers that advertise
  `session_create_permission_modes`. New templates give workers the automation's mode when
  it keeps approval and the server supports it; otherwise the server chooses their mode, as
  `session-orchestration`'s `create` describes.
  Existing worker sessions retain their settings. Customized creation calls in a single
  Instructions field keep **Edit worker instructions**, which focuses that field. Edits
  that remove the template signature or add ambiguous section headings show a notice
  before saving as a single prompt. Instructions must contain text; clearing them shows
  a required-field message. The detail page shows a trigger's instructions only.
- `polling-and-worker-settings`: a trigger's polling session (the automation's model,
  effort, and permissions, used by the session that checks for matches) and its
  **Matching sessions** (**Task session** for one task session) have separate settings, so
  polling can use a lighter model. During creation the agent, model, and permissions
  pickers beside Run on set the polling session, and Advanced settings has a Matching
  sessions group whose values copy the polling settings until changed; another agent or
  Run on target resets them. On edit, which hides those pickers, Advanced settings shows a
  **Polling session** group above Matching sessions. It stays locked while the current
  polling session is reused and unlocks with **Start a new session on the next run**;
  worker changes never rebind the poller. Polling and worker controls use
  `task-polling-*` and `task-worker-*` test ids.
- `source-switching`: editing a recognized trigger whose worker settings can be
  read shows Trigger type with the five integrations (not Schedule). Picking another one opens that integration's
  form with the instructions, Harness for matching sessions, worker placement, and
  the task-session choice carried over and empty conditions; a default name follows the source, a custom
  name is kept. Each integration's scope, conditions and instructions draft comes
  back when switching back and forth, and switching back to the saved source
  restores its prompt. With a valid trigger header, an explicit source-comment off
  carries across sources; an explicit on carries only to a source whose default is
  on. Untouched settings and older unmarked offs take the destination default.
  Headerless tasks retain their existing default behavior. A note warns that saving replaces the old trigger, and the
  save always starts a new polling session (the reset checkbox is locked on); a
  task-session trigger's first match after that starts a new task session.
- `default-project`: new automations select Omnigent Automation. Saving reuses or
  creates that project; canceling creates nothing. The project picker can choose
  another project or remove the default. Editing preserves the saved project.
- `notifications`: Advanced settings has a Notifications switch, on by default and
  hidden from older servers. When off, the session each run starts, and each session
  a run launches on its own (such as a Slack trigger's per-match session), starts muted
  for the owner; child sessions shown inside their parent don't notify separately.
  Viewers it is shared with keep their own choice. A run that continues a session
  leaves that session's mute as it is. Saving a changed switch in the dialog also
  mutes or unmutes the session the automation continues, such as a trigger's polling
  session, as that session's menu does; other existing sessions keep their own mute.
- `workspace`: connected-host setup disables workspace browsing while the
  selected host is offline and asks the user to connect it. Reconnecting enables
  browsing again; saved paths and sandbox setup are preserved. When the default
  sandbox provider supplies a repository catalog and the server supports it,
  sandbox setup shows Repository instead of a folder picker. Provider default
  leaves the repository unpinned; choosing it on edit clears an existing pin.
  Switching between a connected host and a sandbox clears incompatible selections.
  Selecting a Git repository shows the optional Random worktree checkbox. Other
  directories hide the checkbox and its help text. Older servers do not offer the
  option. If an enabled setting cannot be verified, its status and a turn-off
  action remain visible. It defaults off;
  when on, each new session starts in a fresh worktree from HEAD, and continuing
  runs reuse that session's worktree. Editing can turn it off again.
- `harness-settings`: model, effort, and permission controls follow the selected
  harness. The selector shares New Session's deployment restrictions, order,
  and default agent; editing preserves a saved agent outside that list. Harness
  selection, Advanced settings, and saving wait for deployment configuration,
  including during the boot fallback. Sandbox choices do not inherit a connected
  host's readiness badges.
  Codex and Devin efforts follow the selected model; Pi exposes thinking
  levels. Connected hosts and sandboxes supply their own catalogs. Default keeps
  agent settings, and switching harnesses clears incompatible overrides. Catalogs
  are cached per server, user, target, and harness for reopening while offline.
  Shared model queries also separate servers when an embedded workspace changes.
  Persisted catalogs expire after 24 hours; an open dialog may retain its in-memory
  query data, as New Chat does. Switching targets resets model and effort choices.
  Explicitly unsupported sandbox harnesses cannot be saved; temporary catalog
  failures still allow Default. Modes that skip approval, including Antigravity's
  only permission choice, appear only when the server advertises
  `scheduled_task_approval_skipping_modes`. Without it the picker hides them and an
  edit saves the harness default in place of a saved one; non-Claude harnesses also
  need `scheduled_task_harness_settings` for that, so convert their overrides before
  rolling back (Scheduler compatibility and rollback in `docs/AUTOMATIONS.md`).
- `trigger-controls`: continued trigger templates
  show polling cadence instead of schedule controls, Run now, or next-run times.
  New templates use `automation_trigger_poll_minutes` from the server (10–240 minutes,
  default 10), otherwise hourly when the requested cadence is unsupported; saved
  schedules are preserved. For creation events, the initial search covers at least one polling interval
  or one hour, whichever is longer, plus the indexing overlap; change events start from a
  recorded "Watching since" time and never search before it. Both row-menu and detail-page editing keep schedule
  controls hidden. Unsupported
  polling offers an explicit Use server default action without exposing schedule
  fields or changing session mode.
  Replacing the template’s opening sentence in an older trigger's single
  Instructions field restores regular scheduling controls after saving and reopening.
- `schedule`: Repeat → Interval exposes the minute interval directly in the Time row,
  with no timezone selector. Minute schedules preserve their timezone internally and
  expose it beside the end date only when Ends is On date.
  Interval is the first option and needs no popup or Apply step.
  Hourly schedules accept a typed minute from 0 to 59 directly in the Time row.
  Weekly schedules have a separate On row for their weekday selector.
  Custom schedule expands inline into Repeats, Every, On (for weekly/monthly/yearly),
  Month (yearly), and Start time rows. Changes apply to the form immediately;
  saving the automation persists them, and cancelling discards them.
  The initial interval respects the server's minimum, which older servers set by target
  and session mode.
  Custom schedule remains available for other recurrence patterns.
  The shared modal supports ten-minute schedules on connected hosts and in sandboxes, in
  either session mode; against a server without `scheduled_task_subhour_new_sandbox`,
  new sandbox sessions stay hourly.
- `rrule-editor`: the schedule picker opens with a Visual | RRULE toggle (RRULE needs
  `automations_v2`). RRULE takes one rule line, seeded from the current schedule, with
  the timezone below it and the end under Ends; the form checks only its shape, and the
  server reports why a rule can't run on save. A saved rule the visual controls can't show,
  such as hourly 9 AM to 5 PM on weekdays, opens on RRULE, and an edit that leaves it alone
  saves it unchanged. Summaries show such rules as written. Rules with `COUNT=1` stay
  unsupported in the form.
- `capabilities`: Jira, Slack, GitHub, Linear, PagerDuty, and Google Calendar templates require session continuity
  and orchestration. Unsupported servers still allow creation from scratch.
- `tools-note`: the form says which tools the agent needs where the task runs,
  except on an Arclet sandbox, which already has them. Neither the template form
  nor editing a task saved from one shows the Session choice; templates always
  keep one session, and editing keeps only the reset to a new session.
- `responsive`: gallery items have icons, descriptions, access requirements,
  pointer cursors, and keyboard focus indicators. Continued trigger cadence is
  fixed; other tasks expose schedule controls. Name comes first, followed by
  Trigger type during creation and when editing a recognized trigger. The modal opens with Instructions focused.
  Agent sits directly below Run on, outside Advanced. When editing a recognized
  trigger, Harness for matching sessions appears there instead. Run on and session
  mode precede Repeat and Time because both determine the minimum interval. Time
  and timezone are separate controls in the same row. Type a 12-hour or 24-hour time directly; the timezone
  opens its searchable dropdown. Custom schedules use the same typed time input.
  Advanced starts collapsed and contains Workspace or
  Repository, Project, model/effort/permission settings, Ends and, for a
  schedule on a server that supports them, Retries and Overlapping runs. Name remains
  required and editable without opening Advanced; changing instructions preserves
  it. Configured overrides are summarized beside Advanced, and invalid
  settings reveal their controls. Escape closes the active selector or folder browser
  without discarding the automation draft. The footer stays visible while the form scrolls.
  Gallery cards use two columns on desktop and one on narrow screens.
- `prefilled-link`: `/tasks?new=1&name=…&prompt=…&schedule=<RRULE>` opens New
  automation filled in for review; nothing is saved until the user saves, and New
  afterwards starts empty. Spaces don't use it: their **Make it an automation**
  (`navigation.newAutomation`) and the space menu's **Create automation** open the
  same form over the space.

## How to get to it (user POV)

- **Standalone web:** open Automations from the sidebar, then Templates, or
  follow `/tasks?view=templates`. Old `/tasks/templates` links redirect here.
- **Your automations:** select a suggestion beneath the saved automations or
  empty-state message, with All selected and the search cleared.
- **Creation modal:** click New automation on either tab. Schedule is selected
  by default; use Trigger type to select an integration and reveal its conditions
  and session instructions. Returning to Schedule restores the schedule draft.
  Choose Run on, Agent, and session mode above Repeat. Expand Advanced to change
  model, effort, permissions, or an ending; for an integration trigger it also has
  **Start a new session for each match**. On a server that advertises
  `scheduled_task_policies`, Advanced also has **Policies**: its + opens the
  session Info panel's Add Policy dialog, each added policy shows as a chip with
  a remove button, and every session a run starts is given them. Editing an
  automation from its row menu or its detail page shows the saved policies;
  removing chips replaces the list, and removing the last one clears it. A new
  automation starts with the registry's default policies as chips (an
  allowlist of tools, Slack reads limited to a Slack channel trigger's public
  channels, and session containment), under a line saying they can be removed. A Slack trigger that watches
  direct messages watches no channel, so it starts without the Slack channel
  chip, which returns when the trigger is switched to a channel. While the tool allowlist is
  kept, picking an MCP service the allowlist does not list adds a sentence to
  that line naming the service and saying how to replace the allowlist. Create
  stays off until those defaults have loaded; if loading fails, the row shows
  **Couldn't load the policies** with **Retry**. On a
  server without the capability, an automation that still has policies shows
  them with **Remove all** only, since it does not run there until they are
  removed. With `automations_v2` on a server
  supporting sub-hour schedules, use Repeat → Interval
  for a connected host or a continued sandbox session.
- **Omnigent events:** with `automations_v2` and `session_triggers` on (both in
  `OMNIGENT_FEATURES`; `/v1/info` `features.session_triggers` is then true), click
  New automation and pick **Omnigent events** under Trigger type. Tick at least one
  event, add instructions, and save; the list row reads "Runs on <events>" with no
  next run, as do the detail page and a workflow page's automations list. Edit it
  from the row menu or detail page to change the events; filters set through the API,
  such as `agent_ids`, are named under the form and saved unchanged. Without the
  feature the option is absent.
- **Retries:** when `/v1/info` reports `scheduled_task_retries`, which needs
  `automations_v2` and the `automation_retries` release feature, Advanced has a
  Retries row for a schedule: Off, or 1 to 5 retries, starting at 2 for a new
  automation. It starts a run again, right away, when its startup failed before
  the prompt reached the agent. A trigger has no Retries row, since it polls
  again within minutes, and is created with none. The detail page's
  Configuration lists Retries when they are on, and run history labels each
  retry **Retry N**.
- **Overlapping runs:** when `/v1/info` lists more than `allow` in
  `scheduled_task_overlap_modes`, which needs `automations_v2` and the
  `automation_overlap_mode` release feature, Advanced has an Overlapping runs
  row for a schedule. It sets what a scheduled run does while the previous run
  is still going (its session busy or waiting on an approval): **Start it
  anyway**, the default, **Skip it**, or **Queue it**, which starts the run once
  the previous one finishes and keeps at most one waiting. **Queue it** is
  offered only when the list includes `queue`, which also needs the
  `automation_overlap_queue` release feature. A skipped run appears
  in run history with "The previous run was still going.", and one that came due
  while another was queued with "Another run was already queued behind the
  previous run." Run now always starts. A trigger has no such row. The detail
  page's Configuration lists the setting when it isn't the default.
- **Run history chart:** with the `automation_run_history_chart` release
  feature, the detail page of an automation that has run shows a chart above
  its Runs list: one column per day stacked by outcome (Succeeded, Failed,
  Skipped, In progress), over "N runs · X% success rate" for the range, or
  the count alone until a run in it has succeeded or failed. The
  range menu offers Last 7 days, Last 4 weeks (the default) and Last 3 months;
  while another range loads, the last counts that loaded stay, dimmed, unless
  they were of a range without runs. Days are the
  browser's calendar days. Hovering a day, or focusing the chart and moving
  through its days with the arrow keys, lists its counts, and a range
  without runs says "No runs in the last 4 weeks." in place of the chart. A
  range with more than 10,000 runs charts the most recent 10,000 under "Only
  the most recent 10,000 runs in this range are counted." The
  chart follows the Runs list, so a run that starts or finishes while the page
  is open updates it, and a page left open into the browser's next day keeps
  asking for the counts until they end on that day. Someone the automation is
  shared with sees it too. On a
  server that doesn't serve the counts, such as an older one, the page shows
  the Runs list alone, even if counts were on screen. Any other failure says
  "Couldn’t load the run chart.", or keeps the counts already on screen,
  dimmed, under "Couldn’t refresh the run chart. These counts may be out of
  date."
- **MCP services:** when the server's MCP registry is on and `/v1/info` reports
  `scheduled_task_mcp_services`, Advanced has an MCP services row that opens
  the new-chat service list and its sign-in. A new automation starts with none,
  and picking or switching triggers never changes them. A trigger whose
  service is in the catalog shows "Uses <service> MCP" when it is selected,
  otherwise a yellow "Add <service> MCP" button that signs in if needed (or
  opens MCP settings for a pasted-token service) and selects it. Create stays
  disabled, and Advanced opens, while a selected service needs sign-in or the
  list can't load. An edit that keeps a continued session locks the row, since
  that session keeps its services.
- **Editing:** open Edit automation from a row menu or a task's detail page;
  the same workspace and sandbox Repository controls apply. Unrelated edits
  preserve a continued session when the repository is unchanged or a legacy
  directory pin is cleared. Selecting
  another repository unlocks model/permission settings for a new session;
  restoring the saved selection locks them again.
- **Slack thread follow-ups:** after a Slack **Message posted in a channel** trigger
  answers a message in its thread, reply in that thread. At the next poll the
  session that handled the message receives the reply and answers there if the
  reply asks something; no session starts for the reply.
- **Mobile web:** use the same tabs and creation paths after opening Automations.
- **Managed embedded:** open Automations through the host navigation; tabs,
  gallery, and modal use the same components under the host's mount path.

## Driving it with the repro environment

Preconditions: enable session orchestration and scheduled-task session modes.
Use the isolated environment and dismiss the first-visit introduction. The
creation round-trip test supplies its own feature-enabled server and isolated
host; run it with plain pytest and `--ui-skip-build` after building the SPA.
No agent turn is needed.
Minute-schedule checks use the server’s advertised sub-hour capability and `automations_v2`.

- `tests/e2e_ui/scheduled/test_scheduled_tasks_page.py::test_scheduled_task_trigger_template_creates_polling_manager_task`
  covers the preview and Templates tab with reload, plus New automation's
  trigger selector on desktop and mobile. It creates
  a Jira automation and cross-checks the saved schedule and prompt through REST
  with trigger controls always active.
  The mobile preview uses equals with one project; the desktop Templates path selects in with two
  comma-separated projects and verifies that both appear in the saved query.
  The gallery variants reopen the trigger form through the row menu and the detail
  page, edit the instructions and a condition, check the saved header and prompt
  through REST, and confirm no rendered prompt is shown. The
  preview entry runs at mobile width; the Templates entry runs at desktop width.
- `tests/e2e_ui/scheduled/test_scheduled_tasks_page.py::test_ten_minute_host_schedule_round_trip`
  covers new-session host creation, nine-minute rejection, reopening, and switching
  to continuation while preserving ten minutes. In either edit entry point, also
  select a sandbox: ten minutes is valid in either session mode. Against a server without
  `scheduled_task_subhour_new_sandbox`, starting each run in a new session blocks saving
  until the interval reaches sixty.
  Repeat through the row menu and detail page. Without sub-hour support, the
  editor keeps the hourly minimum and displays saved minute rules without rewriting them.
- Omnigent events: start the server with
  `OMNIGENT_FEATURES=automations_v2,session_triggers`, create an event automation
  through `POST /v1/scheduled-tasks` with a `trigger_config` that includes
  `agent_ids`, and open it: the row and detail page name its events, and its edit
  form lists `agent_ids` as kept. To see a run, connect a host, create one from the
  form with **Turn completed**, and finish a turn in another session; a run follows
  within seconds. `CreateScheduledTaskDialog.test.tsx` (`Omnigent events`) and
  `web/src/lib/omnigentEventTriggers.test.ts` cover the form and the saved config.
- `web/src/components/scheduled/triggerTemplates.test.ts` (`Slack thread replies`)
  pins the thread-following prompt rules. To check them live, run a Slack channel
  trigger on a host whose agent has a Slack MCP, post a top-level message, and
  after its worker answers, reply in the thread: the worker's history gains a
  `Slack … replies through …` message from the polling session, and the sessions
  list gains no new session.
- `web/src/pages/TasksPage.test.tsx` covers populated and empty lists, search and
  filter preservation, deep links with an embedded mount prefix, load failures,
  capability gating, and both creation buttons' paths.
- `web/src/components/scheduled/CreateScheduledTaskDialog.test.tsx` covers offline
  workspace browsing in create/edit setup, disconnect/reconnect, preserving a
  saved workspace, and sandbox creation with offline connected hosts. It also
  covers repository/default selections, legacy edits, target switching, and
  continued-session setting locks, plus Random worktree on/off in the shared modal.
  Prompt coverage includes reopening a trigger from its header, saving edited
  conditions and worker settings into it, and preserving an older trigger's hidden
  template text on instruction-only edits.
- `web/src/components/scheduled/RunHistoryChart.test.tsx` covers the run history
  chart: its summary, the stacked columns, a day's counts on hover and with the
  arrow keys (`moves through the days' counts with the arrow keys`), and the note
  on a range with more than 10,000 runs. `web/src/pages/TaskDetailPage.test.tsx`
  (`run history chart`) covers when the page shows it, including a server that
  doesn't serve the counts.
- `tests/browser_ui/test_automation_sandbox_repository.py::test_automation_sandbox_repository`
  uses its own built-SPA browser contract, with a synthetic provider catalog,
  to cover repository creation, replacement, clearing, and reopening on desktop
  and mobile, plus deployment-curated harness choices in create and edit.
  It does not verify actual sandbox execution.
- In the creation modal, choose a connected host and Git repository, enable
  Random worktree, save, and reopen Edit to confirm it stayed enabled. Run twice
  with **Start each run in a new session** on and check that the sessions have distinct
  worktree paths. Disable the option and run again: the new session uses the selected
  directory. With **Start each run in a new session** off, later runs reuse its worktree.
- Create an automation with Notifications off and click Run now: the run's session is
  dimmed in the sidebar, shows Unmute in its menu, and raises no notification or unread
  dot when it finishes. Turn Notifications back on: a continued session (such as a
  trigger's polling session) is unmuted, and the next new session notifies.
- In any integration template, fill in the scope, a condition and session instructions,
  save, then choose Edit: the trigger form reopens with the same values and no
  rendered prompt. Toggle the link checkbox below the trigger, save, and check through
  REST that only the comment or reply step changes; sessions still start either way.
  Hover, focus, or tap the warning icon beside Instructions for each session to
  read the integration requirement;
  Escape dismisses it without closing the modal. The source and link-posting
  warnings stay visible in yellow below the instructions. The run limit and posting
  attribution share one note below the instructions.
- Manually repeat the three creation entry points at a narrow viewport, use
  keyboard arrows to switch tabs, and use browser back after switching. Check
  that no content overflows, switching tabs keeps the heading aligned, and the
  gallery remains directly clickable.
- In create and edit setup, select Claude Code, Codex, Pi, and a permission-only
  harness such as Cursor below Run on. Selecting an agent keeps Advanced collapsed;
  expand it to check that only supported settings appear, model changes
  clear unsupported effort choices, and saved selections survive reopening. A new
  automation starts Claude on Auto, and Codex and Genie on Approve for me, because
  nobody approves an unattended run; choosing Default saves no override. Codex
  also offers Full Access and Bypass approvals & sandbox, and Antigravity offers
  Skip permissions; save one and reopen to confirm it persists. Repeat
  with a sandbox and an offline connected host; saved overrides remain readable.
- With a provider catalog, create an automation from New automation or a template,
  choose the sandbox and a repository, save, and reopen Edit. Change the repository,
  then select Provider default and save again; reopen to confirm both persist.
  Repeat through the row menu and detail page, including at a narrow viewport.
- For managed, repeat in a deployment containing this UI version; local
  standalone evidence does not verify host styling or navigation integration.
- `prefilled-link`: no browser test drives it. `web/src/pages/TasksPage.test.tsx`
  ("opens it filled in once, and New afterwards starts empty") opens
  `/tasks?new=1&name=…&prompt=…&schedule=…` and checks the form and a later New.
  By hand: open such a link, check the filled-in form, cancel, and press New.

## Gotchas

- Templates poll every hour, or every ten minutes for new templates with
  sub-hour support enabled. The server can configure
  new-template polling from 10 to 240 minutes; they do not receive webhooks.
- Templates remain available even if loading the user's automation list fails.
- Selecting a template does not create an automation until the modal is submitted.
- The introduction's Example automations are read-only educational content and
  are separate from these actionable templates.
