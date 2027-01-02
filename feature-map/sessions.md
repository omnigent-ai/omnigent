# Sessions

A session is one conversation with an agent. Users manage sessions from the
sidebar list and from the session header menu: they pin, rename, archive,
unarchive, and delete them, fork or clone them into new sessions, and get them
running again when their runner or host goes away. Most actions are offered in
more than one place (the sidebar row, the right-click menu, bulk selection, and
the header menu), and each place is a separate entry point.

## Sub-features

- `competing-answers`: human submissions wait up to five seconds for another
  answer to finish, then deliver if it failed or return the existing 202 response
  if it succeeded. A claim still held at the cap returns retryable 409. The REPL
  reopens human prompts for up to three attempts, with a short delay, and stops
  automatic answers after one conflict with a neutral note. Chat, Inbox and the
  approval page keep the card pending when another answer is being delivered,
  refresh the pending list, and show an in-flight delivery notice:
  “Another answer to this prompt is being delivered. Reload if it's still pending.”
  A losing UI submission cannot apply deferred policy writes. The winning
  verdict alone settles the prompt, including when Factory is off. The router's
  `session_prompt_answer` tool can decline or cancel prompts and answer plain
  questions. The server refuses every other accept, and a person answers it;
  Claude SDK prompts (permission and MCP prompts) refuse all router answers.

- `siblings`: **Add nested agent** creates a private, fresh conversation in the
  same sidebar family. Its composer follows the server's Add Agent destination
  policy and offers only the clicked member's ephemeral host among existing
  managed hosts, preselected. Siblings have one
  indentation level with curved connectors and are absent from the Agents panel.
  The family's head is an active member, preferring a person's sessions and Factory
  role sessions over sessions another session created, then the founding session,
  then the oldest; archive/delete promotes the next in that order. Compute survives while any
  session remains bound. The representative pins/moves the entire family; nested members have no pin
  action, and legacy individual pins keep their place inside the nest.
  Opening Add nested agent shows a draft row in the family until creation
  replaces it. Navigate away and click the draft row to resume its text, attachments,
  and settings during the same page load. Right-click the draft row and choose
  **Delete draft** to remove it.
  Owned active sessions can move into an existing nest by dragging onto its center
  or choosing **Move session → Nests** in the sidebar menu. Choose a searchable
  destination, or **Remove from nest** to detach just that session. Dragging a
  nested member into the session list above or below a nest removes it; a floating
  **Remove from nest** target is also available without shifting rows.
  Ordinary forks remain standalone and may reuse the source host.

- `main-session`: with `main_session` (off by default), the sidebar's logo opens
  `/main` instead of New session; visiting `/main` directly does the same. That page reads the viewer's Main session
  (`GET /v1/main-session`) and opens it, or, before they have one, shows setup:
  host, directory, agent and model start as New session's do (the last-used host
  and agent), and **Start** creates the session and makes it Main
  (`PUT /v1/main-session`). If the session starts but naming it fails, the
  button reads **Try again**, which names that same session instead of starting
  another. A viewer has one: archiving or deleting it, alone,
  in bulk or with its project, brings setup back, and unarchiving it before
  another is made restores it. In the Main session, a message sent while it works
  goes in at once even with Always steer off; Mod+Enter still queues it.

- `session-grid`: with `grid_sessions_display_ui` (on by default), drag sidebar sessions into a
  conversation to split left/right or top/bottom with a hover preview. Up to four
  independent chats fit in two rows and two columns. Grids live at `/grid/<id>`
  and are saved only in this browser, scoped to server and user.
- `pin`: standalone sessions and family representatives move to Pinned and back;
  pinning a representative moves its whole family. When an embedding client keeps
  pins to the viewer's own sessions (`pinsIncludeShared` or `sharedAvailable` set to
  false), a row the viewer doesn't own offers no Pin, as its hover button or in its row
  and right-click menus. A shared session pinned earlier keeps its pin but stays out of
  Pinned and offers no Unpin on its row.
- `pin-undo`: unpinning shows an Undo toast that re-pins the session into its
  old Pinned slot. The toast closes after 5 seconds, even while the pointer rests on
  it, and its × closes it at once. Dragging a pinned row into a folder unpins it
  without one.
- `pin-reorder`: drag a pinned row onto another pinned row to change the Pinned
  order, which persists across reloads; dropping an unpinned row onto a pinned
  row pins it above or below that row, by the half it's released over, and
  releasing it just below the last pin pins it at the bottom. Only standalone
  sessions and family representatives can be pinned or reordered this way.
- `custom-order`: with `sidebar_grouping_ui` (on by default), drop one of your sessions onto
  another row of the same list, project or group (or use Move up/down) to switch
  Ordering to Custom. Positions are saved on this device and new sessions appear
  above them, except that, best effort, a fork made in this tab is saved right
  below its source when the same list, project or group shows both; a drop on
  another project's row still files the session there.
- `touch-gestures`: on touch screens a row swipes to archive or delete
  (configurable in Settings) and press-and-hold opens its menu, which stands in
  for the row controls the mobile layout leaves out; the sidebar and Workspace
  dividers follow a finger drag.
- `rename`: from the row, the header menu, the header title, or Cmd/Ctrl+Alt+R
  on desktop; long titles are limited.
- `title-instructions`: Settings → General → Sessions → **Title instructions**
  saves personal guidance (up to 4,000 characters) for automatic titles of
  sessions you own. The server adds it after any operator
  `session_title_instructions`; Clear removes only the personal guidance, so
  titles fall back to the operator setting or, without one, the default prompt.
- `default-system-prompt`: Settings saves a default system prompt (up to 8,000
  characters) for all your sessions. It is added to a session's instructions
  each time the session starts on a runner, behind `default_system_prompt`.
  Only a person can change it; an agent's request gets 403.
- `search`: the sidebar's Search or ⌘K / Ctrl+K opens the command palette.
  With the tabs sidebar (`workspace_sidebar_v2`) in a desktop app that can hand
  keys over, ⌘K and the tab chords also work while a browser tab's page has
  focus. Sessions whose title matches list under **Sessions**, then sessions matching
  only in chat content under **In messages** with a snippet; each group has its
  own Show more. Archived sessions match too, marked **Archived**. Before typing,
  ⌘K lists the five most recently updated sessions, archived ones included and
  marked, so a just-archived session leads the list; Find a session by name
  (⌘⌥S / Ctrl+Alt+S) lists active sessions only. Results show project and parent
  session breadcrumbs when available, including when the parent did not match
  the search. Type `#123` or `PR 123` to find sessions linked to that exact PR
  number, including sessions with several PRs. A bare `123` puts linked sessions
  first and also searches titles and messages. **Search older sessions** checks
  another page of links. The session switcher also matches PR numbers among
  active sessions. Desktop and mobile search use the same context. Ctrl-N and Ctrl-P
  step the palette's rows as the arrows do,
  in the Windows and Linux desktop app too: its menu's New Session accelerator
  yields Ctrl+N while the palette has focus (see `composer.md`'s new-session
  hotkey).
  Closing it with Escape, or with a command that leaves focus alone, returns the
  keyboard to the field it was opened from.
- `palette-ui-feature-overrides`: in QuickPick, **Override UI feature flag…**
  sets a reported UI-only flag to Automatic, On, or Off. Choices stay on this
  device for this server; changing one reloads the page. **Clear all flag overrides**
  removes all choices for this server and reloads. In the old palette, search
  **Enable feature preview: new QuickPick command palette** to opt in.
  An amber header flag shows active overrides and opens the picker.
  On touch devices, and for
  **Pull Requests v2** without sidebar v2, with Spaces on, or with the server's
  workspace API off, the picker says why the page won't show.
  **Terminal theme colors** (`terminal_theme_colors`) gives terminal panes, split
  panes and terminal-styled shell output the active theme's colors, custom themes
  included, following theme changes without reconnecting; Off keeps the fixed
  terminal palette.
- `palette-session-commands`: ⌘K lists the open session's header-menu actions
  under **Session**: Add nested agent, Pin or Unpin, Share, Fork, Export,
  Rename, Mark as unread, Create automation, Archive or Unarchive, and Delete.
  Like the header menu, it leaves out Pin and Archive for a Factory role's
  current session. The QuickPick palette (`quick_pick_palette`) always lists
  them; the default palette lists them where `workspace_sidebar_v2` shows
  feature commands. They're offered to the session's owner, as the header menu
  is; one that can't run stays listed with the reason, and a dialog such as
  Rename opens with focus in it. With `quick_pick_palette`, **Go to Session…**
  turns the open palette into the session switcher; Escape returns focus to
  where ⌘K was opened.
- `palette-session-actions`: with `quick_pick_palette` on, ⌘↵ (Ctrl+Enter) on
  any session's ⌘K row lists that session's row-menu actions, such as Open in
  new window, Pin, Rename, Add to project, Mute, Archive and Delete (or Leave
  session; see `delete`); Back returns to the row. Verb-first rows such as
  **Archive a Session…** ask which
  session first, searching as ⌘K does (a pasted `#123` or pull request link
  finds the loaded session linked to it), then list the picked session's
  actions on that verb, or say why it doesn't apply. Each action is checked
  against the session's current state as it runs and uses the row menu's
  dialogs. Archiving or deleting the open session leaves its view; an archive
  opens the session visited before it. In the desktop app the flag also
  replaces Ctrl+Tab's recent sessions switcher with Next and Previous session.
  On macOS, ⌃] / ⌃[ open the held recent-session switcher, from ⌘K too
  (`web/src/shell/QuickPickCommandPalette.sessionActions.test.tsx`,
  `web/src/shell/sessionCommands/SessionActionHost.test.tsx`,
  `tests/e2e_ui/sessions/test_quick_pick_palette.py`).
- `palette-screen-commands`: with `quick_pick_palette` on (off by default), ⌘K
  also lists the open screen's own actions, each run by its button's handler.
  Under **Conversation**: Copy latest response, Copy link to latest response,
  Fork from latest response… (the message's Fork, opening the same dialog), Copy
  latest prompt, Copy link to latest prompt, Go to previous message and Go to
  next message (⌘⌥↑ / ⌘⌥↓, Ctrl+Alt off macOS, the transcript's own steps),
  Scroll to newest message, and Stop response while a turn runs. They target
  the latest message the transcript shows, and one that can't run yet, such as
  before the first response or for an attachment-only prompt, stays listed with
  the reason. With the flag on, Ctrl+Alt+Shift+↑/↓ off macOS is Previous and
  Next session rather than a message step. Under **Canvas**,
  while a conversation pane is open: Back to canvas when it fills the window,
  else Focus conversation or Show canvas beside conversation, and Close
  conversation pane. The open grid's sidebar row adds Rename grid…, which edits
  the row's name in place (opening a collapsed sidebar first), and Delete grid,
  each naming the grid; other grids add none
  (`web/src/components/chat/TranscriptPaletteCommands.test.tsx`,
  `web/src/canvas/useCanvasHeaderPaletteCommands.test.tsx`,
  `web/src/grid/useGridPaletteCommands.test.tsx`).
  On the Inbox, ⌘K lists under **Inbox** the **Inbox filter** setting (the tabs)
  and, for each card, what the card itself offers: Open to respond for an
  approval or question, Open for a file comment, an automation's Open or Mark
  failed as read, and an interrupted run's Open or Dismiss. Under
  **Sessions**, Mark all as read clears every loaded unread session, and the
  open session's **Conversation** group adds Resume sandbox while its sandbox
  sleeps or failed to wake (`web/src/pages/InboxPage.test.tsx`,
  `web/src/shell/markAllReadPaletteCommand.test.tsx`,
  `web/src/shell/resumeSandboxCommand.test.tsx`).
- `workspace-full-screen`: with the tabs sidebar (`workspace_sidebar_v2`), ⇧⌘F
  (Ctrl+Shift+F off the Mac) and the ⌘K row **Make the workspace full screen** /
  **Exit workspace full screen** toggle the workspace sidebar's full screen. From
  a closed sidebar, both open it straight into full screen; a focused browser page
  hands the chord over.
  The classic layout, a phone and a grid route don't offer them
  (`web/src/shell/AppShell.workspaceSidebarV2.test.tsx`,
  `tests/e2e_ui/sessions/test_workspace_sidebar_v2.py`).
- `workspace-panel-toggle`: on desktop the chat header's right-panel toggle sits
  after Share and the session overview control whether the panel is open
  (**Collapse right panel**) or closed (**Expand right panel**), in the same spot.
  The open panel's header, classic or tabs, ends with a separate **Close right
  panel** X after Full screen; the tabs strip hides that X below 240px, leaving the
  header toggle. ⌘⇧B in the desktop app (Mod+Alt+] in a browser) toggles the panel.
  The grid's shared panel and a narrow window's drawer have no X
  (`web/src/shell/ChatHeader.test.tsx`, `web/src/shell/AppShell.test.tsx`,
  `tests/e2e_ui/sessions/test_sharp_panes.py`).
- `workspace-tab-switch-app`: with the tabs sidebar (`workspace_sidebar_v2`), a
  tab's right-click menu offers **Switch app**, and ⌘K offers **Switch app in
  workspace tab** for the selected tab. It closes the tab as Close does and shows
  a New tab in its spot; **Reopen closed tab** brings the tab back at its old
  index, as after any close, with the New tab beside it. Pinned tabs, tabs bound
  to a shell, web page, side chat, agent or space, New tabs, and every tab of a sidebar
  that holds as many tabs as it can have no menu row; ⌘K shows them disabled with
  why (`web/src/shell/workspaceCommands/model.test.ts`,
  `web/src/shell/workspaceTabs/workspaceTabsStore.test.ts`,
  `web/src/shell/workspaceSidebar/WorkspaceSidebarFrame.test.tsx`,
  `tests/e2e_ui/sessions/test_workspace_sidebar_v2.py`).
- `workspace-tab-pin-every-session`: with the tabs sidebar, the right-click menu of a
  Files, Changes, Pull requests, Agents or Tasks tab offers **Pin for every session**,
  or **Unpin for every session** when that page is pinned. It changes Settings >
  Appearance > Workspace > Sidebar tabs, as its toggle there does
  (`web/src/shell/workspaceTabs/WorkspaceTabsPanel.test.tsx`).
- `palette-project-commands`: with `quick_pick_palette` on, ⌘K lists the project
  in view's folder actions under **Project**, each naming it: New session in it,
  Project settings, Rename project and Delete project. The project in view is the
  open session's, or the one the new-session view is filed under, which skips
  New session. Each opens the folder menu's own dialog. A rename keeps the
  folder expanded, and the new-session view follows a rename or leaves once the
  project is deleted. A session filed in a project the viewer doesn't have,
  such as a shared one, offers none. Membership uses the session's project id.
  Owned project homes offer these actions; shared
  Factory homes and homes with unresolved access offer no project commands.
  A confirmed new personal project name can offer New session; submitting the
  composer creates its project first and files the new session by id. A failed
  session create reuses that project on retry. Cached ownership keeps owner
  commands available during a refresh.
  **New project…**
  opens the Projects header's dialog while the sidebar lists projects
  (`web/src/shell/projectCommands/ProjectActionHost.test.tsx`,
  `web/src/shell/NewProjectButton.test.tsx`). A Factory project can also start
  from a starter card on the new-session home; see
  [project mode](composer.md#how-to-get-to-it-user-pov).
- `factory-project-home`: when the server advertises `factory_available` and
  the project has opted in, project home shows stage lanes and ticket search in
  place of session Kanban.
  Cards keep the owner beside the updated time. Text label chips show the kind first,
  then other labels in order, across at most two rows. Extra labels collapse into
  **+N labels**; hover, focus or tap opens a popover listing only the hidden labels,
  and a second press closes it. The needs-human cue stays separate.
  Removing its Home space checks that Home is still the one shown. If it changed,
  removal leaves it linked and shows the current Home instead; see
  [Home space controls](factory-rules.md#how-to-get-to-it-user-pov).
  Selecting a card opens ticket details, comments and
  linked sessions. Details render the description as Markdown and show labels,
  the assignee, the open question (one-click answers for the person it waits on,
  a "Waiting on" line for others), each role's session status and related
  tickets. Both question cards render Markdown with clickable links. A bare `#N`
  or `owner/repo#N` links to the ticket's own linked pull request when it matches
  unambiguously, ignoring repository case. Azure DevOps PRs match bare numbers
  only. Unknown numbers and non-matching repositories stay plain text.
  **Edit title**, **Edit description** and **Add description** enter the
  chosen field; **Save** keeps refused input for retry. Press **Escape** or choose
  **Cancel** to discard inline edits and keep the comment draft. Inline edits
  resume after closing/reopening the ticket,
  and a pending save stays disabled through a remount. Expansion preserves input
  and focus. On desktop, drag **Resize ticket panel** or use its Left/Right keys
  (20px steps), Home (minimum), or End (maximum) to adjust the board/ticket split.
  The width is remembered independently of session panels, clamped to leave
  board space, and restored after Expand/Restore or a temporary viewport squeeze.
  Resizing retains mounted drafts and scroll; phones keep the full-width ticket.
  Activity names each entry's role or person, or a non-role session's cached
  harness product with its icon (falling back to "An agent" when unresolved),
  and shows whom an agent acts for in the actor's hover. Linked non-role session
  cards keep their session title and use the harness icon when resolved, or a bot
  otherwise. Activity tags final and work updates and renders Markdown
  comments with **Show more** for long ones. Agent notes start open. Each actor's
  description-only edits fold into one “edited the description N times” row at
  the newest edit. Expanding lists earlier edits; folds never cross the unread
  line. A long question on the ask card folds behind **Show more** and
  **Show less**, and
  expands to the whole comment that raised it once that has loaded. Markdown
  formatting and links work both folded and expanded; following a question link
  leaves its choices and folding alone. **See the full ask** links to, scrolls
  to and highlights the comment. The comment
  box suggests the project's roles after "@" (a mention sends the comment to that
  role) and follows the normal composer send-key setting: Enter posts by default,
  Shift+Enter adds a line, and the alternate setting uses Ctrl/Cmd+Enter to post.
  Mobile Enter adds a line. Ctrl/Cmd+Enter in the New ticket description still
  files the ticket. To focus the comment box, choose **Reply** on a question for
  you; choices the agent offered show as buttons above it.
  Unsent comments and new tickets stay as drafts in this browser window for the
  signed-in person, and a ticket's or project's go once
  the viewer is refused it. Viewers can read; Editors and Managers can create,
  edit, label, assign and move tickets, and the server still refuses protected
  labels. On servers with ticket filters, **Group** splits the stage columns into
  the lanes the server lists: Owner lanes, where the database compares owner ids
  exactly, or configured Kind lanes, with **No kind** for tickets without an indexed
  kind. **None** returns to the stage board. Each cell pages on its own with
  **Load more**, and **Load more lanes** fetches the next lanes. Lanes past the
  eighth start collapsed and load when
  expanded; folded end stages show as one Finished column there too, reading none
  of their cells. Older servers without ticket-service availability retain the
  sessions board (`web/src/projectHome/FactoryTicketBoard.test.tsx`,
  `web/src/projectHome/FactorySmokeJourneys.test.tsx` for the main board,
  detail, activity and mention flows).
  When beta is available, the **Total spend** control in the project title row on
  desktop and the board controls row on phones shows the last seven UTC days of
  spend. Its daily breakdown identifies
  unreadable totals and offers retry after service errors. Shared Viewers can
  read it. Disabled beta and older servers without beta availability show no
  spend control.
  **Connections** lists Jira, Linear, GitHub, PagerDuty and Slack, each with
  **Open** for its provider page. Source counts and states come from the project's
  connection rules, including paused ones (**Active** or **Paused**); counts read 0
  while Factory beta storage is unavailable. Slack counts linked channels. The
  badge combines these counts. Provider pages list the same rules or Slack links.
  An incomplete summary (rule cap reached) shows bounded counts and
  **More source connections may exist.** A known zero reads **Not configured**;
  an unresolved count reads **Unknown**.
  One shared summary loads only while the menu is open and stays fresh for 30 s.
  Loading or error with **Retry** retains available provider rows; an unsupported
  server shows **Connection details aren’t available from this server yet.**
  Source pages show state/health and collapsed **Connection details** with events.
  **Show more** requests one cursor page, disables while fetching, and keeps loaded
  rows; **Retry** retries a failed cursor page or refreshes already-loaded pages.
  Rule reads do not poll or refetch on focus/reconnect; stale reopening can refresh.
  Owners with source capabilities get **Set up automation** and available
  **Account settings** on source pages. A project without stages cannot start setup.
  On a team project, Managers can change existing rules but not set up automations.
  Other project roles see **Connection settings are read-only for your project role.**
  **Manage in Connections** on a verified watcher's detail page or row menu opens
  its provider page and highlights the row; readers can use the same direct URL.
  An unknown ID shows **This connection isn’t in the loaded list.** without an error
  or automatic paging. Closing clears only the two connection selection parameters.
  Factory off hides Connections; unavailable source capabilities hide owner source
  pages, while Slack remains available with its own Factory/beta gates.
  The board’s **Team** tool, on the rail beside it (`?tool=team`), lists the
  Lead and the active roles. Selecting any member with an active session opens
  its chat beside the current view; the row remains a normal full-session link for new-tab
  and modified-click actions. Pinned roles appear first under **Pinned**, with the
  remaining roles under **Other roles**. With nothing pinned, the list has no section headings.
  Each row has a **Pin** toggle overlaid at its right edge on hover or keyboard
  focus, with a transparent background and the status visually hidden while the pin is shown.
  The status stays in the row's accessible description. Desktop rows reserve no column or
  extra width while the pin is hidden. On touch it stays
  at the right edge, with padding keeping it clear of the status, including **No session**.
  Its tooltip says **Pin to sidebar**
  or **Unpin from sidebar**. Pins belong to the viewer and project in this browser,
  including for Viewers; toggling a pin does not open the session. The Lead is pinned
  by default, and unpinning it is remembered. A role with no session says **No session** and opens
  in the Team dialog, where it starts. Roles with a session show a small line below
  their name: the harness icon and name, then an environment icon, matching the sidebar
  session metadata. Hover the harness or the environment icon to see its tooltip: the
  harness product name (for example **Claude Code**), and the local machine, sandbox provider or connected
  host name. The icons aren't separate tab stops. Starting or failed sandboxes show
  that state; unavailable host details fall back to **Sandbox** or **Remote host**.
  The row's accessible description includes the harness, environment and live status.
  Roles without a session have no metadata line.
  On desktop the
  rail and its open tool run the window's full height, beside the project header.
  **Edit team**, in the tool's header beside close, opens the roles and role-session controls,
  starting on the Lead, whose instructions are its **Charter**. Its list runs
  **New team member** (Managers and the owner), the Lead, the roles, a
  **Retired** group whose **Restore** brings a role back, and **Routing**. A new
  member can start from a role template (**Blank**, **Reviewer**, **Designer**,
  **PM**, **Engineer**) that fills in its name and instructions, then **Add member**.
  A member's name is edited in its header, and its agent and session settings
  fold under **Agent & model**, marked **Project defaults** or **Custom**.
  This section shows the effective harness and permission mode when available.
  The owner can use **Permission mode** to replace an unsupported choice or
  **Remove permission_mode** to inherit the default. On pi-native it offers only
  **Ask before Pi’s changes**, and only on a server that declares Pi's role mode;
  an older server offers none (see [Factory rules](factory-rules.md#sub-features)).
  Human Managers can also use that section for owner-authorized placement and
  agent repair; see [Factory rules](factory-rules.md#sub-features). The same path
  is available from the phone's project tool picker → Team → Edit team or No session.
  Under **Routing**, **Receives routed events** picks the router, and under
  one **Reviewer** section, the project owner or a Manager can use **Add reviewer**
  and each role's **Remove** button to keep an ordered list of up to five reviewers.
  It explains: “The reviewer gets each ticket when it moves to <review stage name>.”
  The configured stage name falls back to “the review stage” when unresolved.
  Any selected reviewer can approve changes; tickets entering review go to every
  listed reviewer. The owner or a Manager in person can add roles created by the Lead.
  On a project whose Factory was first turned on since the Lead could, the Lead's
  own session can also choose them, once, with its `reviewer_set` tool, as
  `/setup-project` does. Any choice of reviewers, or deleting a reviewing role, ends
  that, and on older projects the owner chooses them here.
  Removing one preserves the remaining order. Removing all shows
  **No reviewer: you review changes yourself.** to the owner and
  **No reviewer: the project owner reviews changes.** to everyone else.
  Shared Viewers and Editors can read the selection but cannot change it.
  Older servers show the same explanation and empty state in one **Reviewer**
  section beside their single-reviewer selector.
  With the `factory` feature on, New project offers a **Factory** switch, on by
  default. While Factory is on, it reuses Project settings' Agent picker and
  supported Model, Effort and Default permission mode fields. Lead eligibility
  waits for the role-mode catalog; picking an agent with another harness resets
  Model, Effort and Default permission mode. The owner can also enable or disable
  the board in Project settings
  (`web/src/shell/NewProjectButton.test.tsx`,
  `web/src/projectHome/FactoryTeamDialog.test.tsx`).
  **Config → Agent teams → Routing** has the single **Reviewer** section above,
  with no separate setup card. Only when the project has a review stage (the settings'
  non-empty `review_stage`) and no reviewer is set does the owner see a dot on
  the rail's **Team** tab (on phones, on the header's ⋯ menu and its **Team** item).
  Attention uses the short label **Reviewer not set**, so the tab reads
  **Team: Reviewer not set**.
  Approval rules don't affect it. With no review stage, or on an older server that
  doesn't report one, there's no notice. It reads `review_stage` from the existing
  settings observers, with no additional settings observer or polling.
  The Team tool starts with **No reviewer — Set up a reviewer for tickets in the
  <review stage name> stage**, using the configured stage name (or **the review stage**
  when unresolved). Its inline **Set up a reviewer** button opens **Config → Agent teams → Routing** and focuses
  the picker in that **Reviewer** section (or Routing in the legacy Team dialog).
  The notice and attention marks clear once a reviewer is set
  (`web/src/projectHome/FactoryTicketBoard.test.tsx`,
  `web/src/projectHome/FactoryTeamDialog.test.tsx`).
  When Factory and beta storage are available, **Connections → Slack → Open**
  shows channel links to project readers. The owner, or a Manager on a team project, gets
  **Link channel** and immediate **Disconnect** via the server’s `creator_controls`;
  `slack_connection_available` hides only new linking. Other readers see no management actions.
  Paste a Slack channel link or enter its ID; client links also fill the workspace
  ID, while Copy-link URLs need no workspace ID.
  A client link replaces the workspace ID, including a manually entered value;
  archive links and raw channel IDs preserve a manually entered workspace ID.
  Linking also creates one private continuing Slack manager automation for the channel.
  Scheduling runs on the session plane today; moving per-project Factory automation scheduling
  to the project service is planned for a later change.
  **Pause**/**Resume**, **Repair** and **Disconnect** are on the Slack page today, for the
  watcher's desired state, with identifiers and owner diagnostics in **Connection details**.
  Repair rebuilds the generated watcher from its binding and preserves an accepted Pause.
  Open watcher shows status and history in a read-only Automations view; the server
  refuses changes and deletion there, also for a retiring watcher awaiting cleanup.
  Only the current active private watcher polls.
  Sessions stay private even when new sessions are public by default. A failed **Disconnect**
  keeps the link and channel claim for a retry until cleanup succeeds. **Repair** and **Disconnect**
  delete only watchers the link created.
  While the project is opted out, its watcher stays managed and inert: Automations refuses
  edits, deletion and Run. With Factory off, the owner can edit and delete the automation
  normally; turning Factory back on after it was deleted, or its prompt, schedule or
  session changed, shows Needs repair.
  Start the Lead to receive requests.
  `web/src/projectHome/FactorySmokeJourneys.test.tsx` covers pasted links, the link lifecycle,
  manager status and repair, and keeps the section unmounted without Slack requests
  when project Factory or beta storage is off. The server's ownership, channel
  uniqueness and route gating contracts are covered by
  `tests/server/test_factory_beta_slack_link.py`.
  Jira, Linear, GitHub and PagerDuty connection rules are read-only through the server
  for now: `GET /v1/projects/{project_id}/connections/rules` (optional `provider`,
  `after` and `limit` up to 50, filtered by provider before paging) and
  `GET /v1/projects/{project_id}/connections/rules/{rule_id}`. Every member sees each
  rule's source label, events, desired state and watcher health state, plus the deprecated
  fixed `destination` (`lead`) and `post_ticket_link` (false) until 0.29.0. Only the
  project owner, not Managers, also gets the provider instance, scope, filters,
  revision, the connecting account, health's action and reason, and the deprecated fixed
  `destination_project_id` (the rule's project) and destination stage (null)
  (`can_manage: true`). Non-members, opted-out projects and Factory off get 404, and
  rules that can't be read are left out of the list. The reads never change a rule or
  its watcher (`tests/server/test_factory_connection_rule_reads.py`).
  Managers, the owner included, also get **Share** in the project's ⋯ menu to
  list, grant and revoke Viewer, Editor and Manager access. The smoke journey covers an owner granting
  and revoking Editor access. The server refuses levels its sharing mode
  disallows (`tests/server/routes/test_factory_routes.py`).
  **Lead chat**, above Files on the board's rail, toggles the Lead's existing
  in-page chat panel beside the current view (Home, Board or Config) and shows its
  pressed state, reusing the panel's URL state.
  The last ticket/session panel is remembered per viewer and project, restored on initial
  arrival or an in-app link (not Back or Forward), and forgotten when closed. The ticket
  shows beside every view; each view remembers its own side chat, so switching views
  brings back the chat that view last had open.
  When the panel moves from one team chat to another, its header gets **Back to
  {name}**, which returns to the earlier chat as the browser's Back does.
  It's hidden without an active Lead session. Without the rail (phones and narrow windows),
  the header's Lead avatar button, **Open {Lead name} chat** or **Close {Lead name} chat**,
  toggles it on every view; phones show it unboxed. On desktop, **Chat with {Lead name}**
  in the project header opens the same panel on every view for Editors and above; clicking it again
  focuses the open chat. **New ticket** stays beside it as a secondary action.
  `web/src/projectHome/FactoryProjectToolsRail.test.tsx` and
  `web/src/projectHome/ProjectHomeHeader.test.tsx` cover these actions.
  With project pages on, a Lead start that fails or is still pending after one
  retry falls back to the board with `?lead=open`. The Lead panel opens once the
  roster shows a session, unless the viewer opens another panel first. A failed
  start with no session opens Team and shows the reason in a toast
  (`web/src/projectHome/FactoryTicketBoard.test.tsx`, "Factory team session panel").
  **Files**, on the same rail (`?tool=files`), opens a closable panel beside the
  board, with a loaded-file count, Upload, a New menu (Folder… and Link…) and
  folder navigation. Old `?view=files` links open it in place, keeping their
  folder. Files hides behind an open ticket and returns when the ticket closes.
  Where a window is too narrow for the board, an open ticket and Team or Automations side
  by side, the tool takes the ticket's place until it closes; opening another ticket
  closes the tool.
  On phones, the project’s ⋯ menu opens Files, Team or Automations full-screen, keeping the
  board mounted; closing it restores the same board context. Ticket detail
  lists its attachment history, including unavailable deleted files. Viewers
  preview raster images, PDFs, Markdown and text or download files; Editors
  upload, move, delete and review them. HTML and SVG offer download only.
  Markdown uses hardened Factory prose: remote images are blocked and raw HTML
  stays text. **View mode → Source** exposes literal Markdown for text selection and
  comments. Unsent new-comment and comment-edit drafts stay in this window, scoped
  to the person, project and file, and survive reopen, refresh, mode changes and
  temporary read refusals. A successful permanent deletion clears them.
  Ticket → Attachments → **Upload file** accepts the server-supported
  image, PDF, text and code extensions. Large files stay download-only instead
  of allocating a browser preview.
  Older ticket servers without file routes keep usable tickets and show a
  Files-unavailable state; Factory-off links show no files or attachments
  and make no Factory requests (`web/src/projectHome/ProjectFilesView.test.tsx`).
  Editors choose **New → Link…** in Files or **Add link** in Ticket →
  Attachments. The compact **Add a link** dialog focuses URL first, followed by
  Name (optional); Add link stays disabled until the HTTP(S) destination is valid.
  Omitting the name uses the host locally, without fetching the destination.
  Files uses the current folder; Attachments associates the link with that ticket.
  Link rows show a chain icon, name, type/time and an external-open indicator.
  The name opens compact details (URL-first editing for Editors); existing
  descriptions remain visible. The adjacent external-open icon opens the site
  explicitly in another tab. Editors use the row’s
  ellipsis menu for **Rename…**, **Move to…** and **Delete…**.
  Links have no downloaded content or in-app discussion preview; the generic
  file-comment API remains compatible. A refused edit refetches the record and
  hides stale details if read access is also refused. Other failed saves retain
  the draft, and an earlier save cannot close a newer reopened dialog. On an
  older server, link-create 405/501 disables only Link… and Add link across the
  two surfaces; Folder… and uploads remain available. The same component suite
  covers these states; destination safety is covered by
  `web/src/lib/projectLinkUrl.test.ts`.
- `factory-project-automations`: the board's **Automations** tool, on the rail
  (`?tool=automations`) and in the phone ⋯ menu, lists the automations filed under
  this project. It appears only when automations are on and the server files them
  under projects (`scheduled_task_projects`). The caller's own rows come first, then
  the automations shared with them (`scheduled_task_shared_with_me`), read through
  every page. Each row is the Automations page's row: with `automations_v2` the whole
  card opens the automation's page, and a Paused pill shows only when paused. An
  owner's ⋯ menu runs, pauses or resumes, or edits it; Edit opens that page (the
  Automations list without `automations_v2`), and deleting stays there. A shared row
  reads **Shared by** the owner and has no menu. A failed last run shows a red ⚠.
  Loading, empty and error states apply, the owner's empty state offers
  **New automation**, and no cost or spend is shown
  (`web/src/projectHome/FactoryProjectAutomations.test.tsx`).
- `factory-ticket-pull-requests`: a ticket lists the pull requests its comments
  and edits added as outputs. Editors can choose **Attach PR** in this section's
  header, even when it is empty, enter a URL, then **Attach** or **Cancel**.
  Enter attaches the PR; comment drafts and posting stay independent. A failed
  attachment keeps its URL, including after reopening. PR activity entries open
  readable repository/number links. `web/src/projectHome/FactorySmokeJourneys.test.tsx`
  covers attaching a PR, reopening the ticket and rendering its links.
  Viewer credential access is covered by `tests/factory/test_ticket_journeys.py`.
  Server status payloads for draft, open, closed and merged PRs, merge conflicts
  and CI reads are covered by `tests/server/test_github_pr_status.py`.
- `archive`: archived sessions leave the main list and appear in the archived
  view (Settings › Archived), which can be searched by title or message text,
  filtered by project, and paged. A search with no match names the query;
  clearing it restores the list. A failed load or search shows Retry instead
  of an empty list. On a server with worktree
  cleanup, archiving a session that has a git worktree first asks whether to
  also delete the worktree (the branch is kept); Remember my choice saves the
  answer, which Settings → Git can change later. Archiving a session whose agent
  is still working, waiting on an approval, or running background work first
  asks to confirm, since archiving stops it; Cancel or Escape keeps the session.
  When the session's sandbox provider has `stop_on_archive` on (or its launcher
  decides so), archiving also stops the managed sandbox when no other session
  uses it (another session on the host, or a side chat or sub-agent of the
  session, keeps it running); the next message after an unarchive resumes it,
  unless the managed sandbox reaper has terminated it by then. Each archive
  shows an "Archived N sessions" pill with Undo and View archived; archives in
  quick succession merge into it. It closes within 5 seconds of the first
  archive, even while the pointer rests on it, and its × closes it at once
  without undoing.
- `row-quick-actions`: on non-touch desktop clients with a sidebar narrower than
  320px, hovering a row immediately opens Pin, Archive and the "…" menu in a
  panel beside it. The same panel expands to session details after the usual
  delay; skimming preserves whether details are expanded. Keyboard focus keeps
  the actions inline and opens only the delayed details. Wider sidebars and
  touch clients keep inline hover actions; mobile and editing show no panel.
  Settings → Appearance → Sidebar → Show Pin and Archive buttons on session
  rows (on by default) turns off those two buttons, leaving both actions in the
  row and right-click menus. Pin controls, including the session header menu,
  are available only for standalone sessions and family representatives.
- `stop`: Stop session on a hosted parent ends its runner, including side chats
  and sub-agents sharing that runner. Conversation histories are kept.
- `side-chat-lifecycle`: generic side chats reuse their parent's live runner;
  closing one stops only that chat. Starting one from a stopped generic hosted
  parent relaunches the parent first, then shares its replacement runner. An
  existing side chat whose shared runner exited does the same on its next
  message or Resume. Only the session's owner can start side chats. A side
  chat started on one device appears as an existing side-chat tab on the
  owner's other devices. Selection and closing tabs stay local.
- `side-chat-settings`: choose a supported model or effort in the side-chat composer;
  selections apply to that chat's next turn independently of its parent, in the
  desktop panel and mobile drawer. Generic side chats allow selection before or
  after the first message. Native Codex controls appear after child creation and
  require a runner that supports side-chat settings.
- `side-chat-rename`: a side-chat tab can be renamed in place; a blank name
  restores its "Side chat N" label, and other tabs keep their numbers. Names are
  saved in the browser for the signed-in account, apart from the workspace store;
  other accounts in the same browser don't see them, and they do not follow the
  chat to other devices. They survive reload and tab creation, including an edit
  still open when the chat is created. Sub-agent tabs are not renamed.
- `side-chat-quotes`: Ask in side chat adds selected parent text to the visible,
  writable side chat; Reply on side-chat text quotes it in that chat. Both preserve
  interleaved comments and existing attachments; removing a quote keeps its comments.
  Live side chats accept pasted images in every reply text field, except Codex
  side chats, which take text only and refuse attachments.
- `side-chat-anchors`: Behind the `side_chat_anchors` release flag (off by default), Side chat from here, in a response's hover actions, starts a
  side chat whose copied history ends at that response; other entry points copy the
  whole history and record no response. A side chat started from a response records it,
  and the parent shows "1 side chat" or "N side
  chats" under that response: one opens its tab, several open a menu. Only the owner
  sees them. Neither appears inside a side chat. The action is withheld for Codex native
  sessions and while a response is streaming, but a link already recorded for an
  earlier response still shows. Side chats not started from a response get no link.
- `unarchive`: offered on archived rows, in bulk selection, and in the header
  menu of an archived session. Unarchiving a row in Settings › Archived opens
  the restored session, unless you have moved on before it finishes. An archived session opened from ⌘K search or a
  link also gets its row on the live sidebar views while it is open, outside
  Pinned and project folders, so you can unarchive it from that row. A shared
  session opened from search lists on All and Shared, without Unarchive unless
  you own it. A shared session opened by direct link gets no row unless you
  have owner-level access, because the session response carries no owner.
- `delete`: confirmed, then removed from the list and the server. Only the
  owner gets Delete. Someone the session is shared with gets **Leave session**
  in Delete's place, in the row menu and in the palette's session actions. On
  a server that turns leaving off, they get Delete greyed with the owner-only
  reason instead.
- `export`: Export in the header menu saves the transcript as a local file.
- `share`: Share in the header menu or ⌘K opens the session's Share dialog. The
  role menu on the add form and each person's role menu offer Viewer and Editor.
  With the server's `comment_sharing` feature on, both also offer **Commenter**
  between them: a Commenter reads the session and its files and can leave
  comments, but can't send messages or change files. With the feature off,
  Commenter isn't offered, but an existing Commenter grant still shows as
  Commenter. Under read-only sharing the add form drops Editor, so it offers
  Viewer, plus Commenter with the feature on, and each person's role shows as a
  fixed label. General access offers only Viewer and Editor. The info button
  beside **Viewers can see files** explains file access by role: Commenters
  always see files and can comment, and Editors can also change files
  (`tests/e2e_ui/collaboration/test_comment_permission_level.py`).
- `unread`: Mark as unread flags a session to revisit and survives a reload,
  including for the session being viewed. Its dot appears once the turn is
  idle; approval and error indicators can take precedence. A row showing the
  unread dot offers Mark as read instead. Bulk selection also offers these actions.
  Reading a session or marking it read or unread usually reaches the user's other
  open clients on their next session-list update, without a reload (best-effort
  while read state lives in server memory). Opening an explicitly-unread session
  from Inbox or another page clears its unread state on both clients; reloading
  that session without navigating away keeps it unread.
  Unread sessions are not listed in the Inbox and add nothing to its sidebar
  badge; their approvals and questions still are and do
  (`tests/e2e_ui/approvals/test_inbox_unread.py`).
  Behind `automations_v2`, an automation's detail page shows the same unread state
  on each run that started a session: a run that succeeds while the page is open
  is marked unread, and opening its session from the run row clears it there and
  in the sidebar.
- `background-work-notifications`: Settings → General → **Wait for background
  work before notifying** holds a finished turn's notification and unread dot
  while the session's background work outlives the turn, then delivers them
  once it ends. Approvals, questions, failures and Mark as unread are not held.
  The separate macOS desktop delivery mode, sound, preview, test notification,
  and system-settings controls are mapped under `desktop-notifications` in
  [Preferences and config defaults](./preferences.md).
- `project`: **Move session → Projects** in the sidebar (Add to project in the header) puts a session in a
  project folder from the row menu, the header menu, or the header's folder tag.
  Agents file sessions the same way with `sys_session_update` (see
  [session orchestration](session-orchestration.md)). With live Factory availability,
  canonical Factory role rows show their project as information and hide direct
  project/nest reassignment in the header, sidebar, drag actions, bulk filing and
  session palette. Rename and reorder remain available. A role's current session
  also offers no global Pin or Archive: the header and row menus, the row's quick
  buttons, ⌘K and the Pin and Archive shortcuts leave them out, bulk archive skips
  it and archives the rest, and dragging it into Pinned doesn't pin it. Kanban card
  menus never offered Pin, so they only hide Archive. A role's replaced old session
  keeps both once the project's roster is cached; they stay hidden while it isn't
  cached or the role has no active session. The project Team pin is separate and
  unchanged. Factory off restores the normal actions. This is a UI
  convenience: an ordinary nest representative can still file its whole family,
  including a hidden role member; API and CLI filing rules are unchanged.
  `omnigent claude|codex --project NAME` files a new native session at creation,
  creating the project if missing and keeping the launch directory as workspace.
- `project-create-run-on`: New project's **Run on** picks a connected host or a
  sandbox provider (behind the `project_repository_creation` release feature, on by
  default; append `-project_repository_creation` to keep the folder-only dialog).
  On a host, **Folder** keeps the optional working directory; **Repository** clones
  a URL and optional branch into **Clone into** (default `~/<repo>`) before the
  project is saved, and the dialog stays locked until the clone and save finish.
  On a sandbox, only the repository is offered and it is saved, not cloned, until a
  session starts. Older servers keep the folder-only dialog. With the `factory`
  feature on, the dialog also offers Factory, on by default, and turns it on after
  creating the project. Factory projects save the chosen agent and supported
  model, effort and permission defaults before starting the first Lead. The owner’s
  **Agent** picker saves an agent / harness default; **Clear** removes that choice.
  Picking a different effective harness resets Model, Effort and Permission mode
  to their defaults; another agent on the same harness keeps the current values
  (see [role-placement](factory-rules.md#sub-features)). The controls
  match Project settings; empty model catalogs show a disabled picker with a
  host hint. Create waits for role-mode discovery, explains unsupported Lead
  choices, and keeps submission blocked while the permission catalog loads.
  Agent / harness default saves no permission override; Cursor and Devin need
  an explicit supported mode unless the server declares their role default.
  Pi offers Ask only when the server declares it. A Factory sandbox with a
  repository catalog offers only that catalog and **Provider default**, without
  a branch; switching from a free-form
  repository requires a supported pick or another host. If setup cannot be confirmed,
  it keeps the created project for retry, including when the open dialog is reopened from ⌘K. Turning the switch
  off creates the project without a Factory request
  (`web/src/shell/NewProjectButton.test.tsx`). Both the sidebar and canvas dialogs
  open a new Factory project's full-page Lead chat. The sidebar only expands
  other projects (`web/src/shell/Sidebar.newProject.test.tsx`). Turning on Factory
  in settings opens the chat only if the project still needs setup and there are
  no unsaved edits. The empty Lead chat offers **Explain how Factories work**
  and, with beta on, **Help me set up my team**. It and the board's **Set up my
  project** send the `setup-project` skill, with any queued brief, every line of
  it, as its arguments. A terminal Lead gets it in its own syntax:
  `$setup-project` in Codex, `/skill:setup-project` in Pi, `/setup-project`
  elsewhere. A Pi Lead starts in Omnigent's `ask` mode: the server asks before
  Pi's own tools but reads, before `sys_terminal_launch`, `sys_terminal_send`
  and `sys_session_create`, and before `project_ticket_file` files on another
  board. Other Factory tools follow Omnigent policy only. The skill asks one
  question per turn (goal, scope, review, workflow stages, then the plan),
  skipping what the brief answers, and ends each on a question block.
  Factory Lead and role chats have a **View board** header link that opens the project's board.
- `project-rename`: the project menu opens a dialog with the name selected;
  typing replaces it without losing characters as the menu closes.
  Double-clicking the folder's name renames it inline instead, like a session
  row; a rejected name shows a toast and keeps the old name.
  On desktop, owners can also click a Factory board's title to rename it inline.
  Other projects rename from the project menu or sidebar.
  Enter or blur saves, Escape cancels, and editing stays disabled until the rename
  finishes. A saved rename follows the new project URL without waiting for the list refresh.
  Agents rename projects and set their emoji with `sys_project_update`, and
  rename, pin or archive
  sessions with `sys_session_update` (see
  [session orchestration](session-orchestration.md)).
- `project-show-more`: an expanded project folder lists its five newest
  sessions; each Show more slides five more in until none remain. A click skips
  server pages containing only hidden rows, up to twenty page fetches per click, and
  removes Show more when the server is exhausted. Re-expanding
  starts at five again, the open session stays listed once the sidebar has
  loaded it, and Show more carries the badge of a hidden session that needs
  attention or is unread. Filing a session into the folder leaves its listed
  rows as they are, so an older one lands behind Show more. Settings →
  Appearance → Sidebar sets the count per Show more (5 by default, 1–50, per
  device); turning off "Collapse project sessions behind "Show more"" lists
  every loaded session and loads more as the sidebar scrolls, with no Show more
  row.
- `pinned-spaces-fold`: with the `spaces` feature on, the viewer's pinned
  spaces list under **Spaces** in the sidebar and fold like a project folder.
  Spaces' icon turns into a chevron on desktop hover (on touch layouts a chevron
  follows the label); the chevron, or Left and Right with the row focused,
  folds and unfolds the pins, and a click elsewhere on the row opens the Spaces
  page. Folded, only the open space stays listed, and Spaces carries the state
  of the pins it hides, counting a session that several spaces share once. The
  choice is kept per device. Expanded, the list shows five pins and a Show more
  row that adds five more and carries the hidden pins' state; the page holding
  the open space always shows, and each expand starts at five again. The page
  size is fixed; the project folder setting does not change it.
  **Edit sidebar…** can hide Spaces and its pins; Spaces then stays reachable from **More**.
- `bulk-actions`: select several rows, then mark as read or unread, archive,
  unarchive, or delete them.
- `fork`: fork the whole session or from a message; the fork keeps images and
  their files, elapsed "worked for" time, and can switch agent or host.
  For a native target, the fork dialog also offers model, reasoning effort,
  and permission mode pickers; with a model picker (including Cursor) the
  Model row lists the chosen host's models, and an untouched Model row sends
  no override, so a failed or missing catalog cannot pin a model. Forking onto a new sandbox lists the sandbox's
  models as New Chat does. A long model list from several creators (Pi)
  shows creator headings; it has no search or collapsible groups.
  Closing the dialog mid-clone keeps the clone running: a toast reports it
  (with **Open** on success), and reopening the dialog shows it again.
  Dismissing that toast stops tracking the clone, so a new one can start.
  A fork bound to another host or directory than its source tells its native
  agent at launch that the source's uncommitted and local-only files stayed
  behind, so it doesn't debug their absence.
- `fork-custom-agent`: switch to one of your custom agents (installed, imported,
  or discovered from an existing session), as well as to a built-in agent; the
  fork uses the chosen agent.
- `fork-sandbox-repositories`: edit the inherited repository list before cloning
  onto a fresh sandbox. Add repositories from connected GitHub search or by URL,
  remove repositories, and choose each branch independently. Providers that
  support multiple repositories allow several; switching to a single-repository
  provider keeps the selection visible and asks you to remove the extras.
  Each repository starts on its current branch if pushed, otherwise its original
  launch branch. A quiet note explains an unpushed branch's fallback; unavailable
  source workspaces retain their original selections.
- `fork-access`: require read access to the source and, for a custom target,
  its owning session. The caller owns the fork; source grants are not copied.
- `unsupported-sandbox-actions`: Databricks Sandbox and Arclet host-switch
  controls stay visible but disabled, with hover and keyboard explanations.
  Their forms cannot submit. Fork is not restricted for these sessions.
- `switch-host-sandbox`: on a server that offers managed sandboxes, Switch host
  on a session running on a connected machine also lists a new sandbox per
  provider. Picking one asks for an optional repository and branch, then moves
  the session there with the same launch progress a new sandbox session shows.
  A refused launch keeps the dialog open, with the old host offered again. The
  reconnect dialog's Switch host opens the same picker, so a session whose
  machine is offline can recover onto a new sandbox too. Only providers whose
  `/v1/info` capabilities report `accepts_session_move` are offered (not those
  that manage sandbox profiles), and none once the session has no host.
- `failed-sandbox-placement`: the **Sandbox launch failed** banner offers
  **Choose a sandbox** only to the session owner. It opens the existing Switch
  host dialog for that session, where the owner chooses placement and repositories.
  Opening or cancelling the dialog provisions nothing; recovery starts only after
  explicit submission. A refused request stays in the dialog with its error.

- `clone`: copy a session into a new workspace, including a typed `~` path.
  Participating sandbox providers require a [profile selection](sandbox-profiles.md)
  before submission, including branch clones.
- `reconnect`: a stopped or stranded session shows a reconnect affordance and a
  dialog with the command to run; the desktop app reconnects a local host
  itself, and starts an Arca host recognized by its saved ID or default name
  from the same action (the desktop's Arca console still asks before running).
  A failed attempt opens the dialog for retry; so does an Arca connect after
  which the server still lists the session's host offline (usually because the
  host came back under a new ID), with **Switch host** to move the session.
  States: reconnecting (spinner), reconnect failed (retry), host offline.
- `host-recovery`: individually opted-in hosts request continuation after their
  local state is ready. Lost runners resume witnessed interrupted root tasks with
  a hidden system-tagged prompt; Stop, newer input, approvals, and archive win.
  Completed turns stay stopped. Automatic launch retries are bounded and survive
  a server restart. Embedded deployments stay off until their deployment gate allows it.
- `interrupted-run-inbox`: when a host or runner disconnect stops a top-level
  session's turn (or automatic recovery fails), the Inbox lists a red **Run
  interrupted** card, counted in the badge. It stays
  after the host reconnects, until the agent produces output, a new turn starts,
  the user stops it, or the viewer dismisses it. **Resume** (editors only) sends the
  same system-tagged continue prompt host recovery uses; an offline host keeps the
  card with a retry note. **Dismiss**, Mark all as read and ⌘K hide that one
  interruption for this browser; a later one shows again
  (`web/src/pages/InboxPage.test.tsx`,
  `tests/server/routes/test_disconnect_outcome_recovery.py`).
- `workspace-recovery`: a missing-workspace error offers **Continue in another
  directory…**. Choose an existing host directory, optionally with a new git
  worktree of it, to fork the conversation into a new session; the original
  remains available and missing files are not restored.
- `compaction-model-recovery`: a Codex turn that failed while compacting on the
  previous model shows the provider's error and why on a gray error card, with
  **Fork session…**. A spent-budget card is gray for every harness, since it
  isn't an Omnigent failure. Rate-limit and transient failures keep **Retry**
  instead and point to Fork in the session menu. A fork onto another model
  rebuilds the conversation from its history instead of cloning Codex's rollout,
  and fails rather than starting empty if that rebuild fails; the original is
  unchanged.
- `message-recovery`: a message racing initial runner binding or replacement
  reaches the available runner without a false failed turn. Native sessions
  initialize before delivery, including when an idle reconnect already restored
  the tunnel. Later messages reuse that generation's completed initialization;
  SDK sub-agents reuse their loaded session state.
- `import-progress`: import recent sessions or one session by ID from an online
  machine. Settings shows a spinner and count; the sidebar heading retains
  progress after leaving Settings. Results list every session saved in the run as
  it is saved, failures stay visible with their reasons, and sessions with no
  history sit in a collapsed skipped notice. Retry re-runs the original selection.
- `resume-imported`: an imported session can be resumed onto a chosen local host,
  or onto a new managed sandbox with a chosen sandbox profile.
  Pi imports retain readable history and compaction checkpoints; continuation
  uses the latest summary, retained context and subsequent turns.
- `recent-switcher`: the desktop app opens the five most recent sessions with
  Control+Tab; Tab and Shift+Tab cycle, releasing Control switches, and Escape cancels.
- `browser-storage`: browser soft tabs, including one opened by the agent, share
  cookies within a session; different sessions stay isolated. Navigation stays
  per-tab. On macOS the browser toolbar can also import cookies from a local
  Chrome profile into that same session jar (Site scope picks all websites, the
  default, or the current host or a parent domain); the copy is in-memory and
  never written back to Chrome.
- `canvas-workspace`: Main and project boards show only your sessions, including
  cached previews and reloads. Canvas collapses the shared sidebar on entry; clicking a
  card opens its session beside the project board. Switching cards keeps
  drafts and board state; resize, focus, and close controls adjust the split.
- `canvas-mobile`: the board and selected session use the standard top-left
  hamburger to open navigation. Back to canvas retains the selected project
  across deep links and reloads.
- `canvas-navigation`: Canvas uses the same collapsed-sidebar button and hover
  preview as other pages, including the macOS titlebar controls. Opening it
  reveals the shared destinations, including Usage when enabled.
- `canvas-create`: the plus button on Main or a project opens the new-session
  composer; sending returns to that board with the new session selected.
- `canvas-session-health`: an opened Canvas session receives host health and
  live updates even before it appears in the loaded sidebar pages.
- `view-options`: the one filter menu, on the Projects header, with Grouping
  (Default / Status / Harness / Created / Updated), Owner (Me / Others checkboxes), Archived as a separate on/off row, Ordering
  (Updated / Created / Custom) and Property visibility (Harness / Project / Updated / Environment / Repo /
  Branch) submenus, saved per device. Property visibility → Project names a row's project (its emoji, else a
  folder glyph) under the title wherever the row isn't inside that project's folder: pins,
  Shared with me, and every grouping but Default. On phone layouts a submenu replaces the menu's list under a
  back row with its name, and reopening the menu starts at the main list.
  With `quick_pick_palette` on, ⌘K offers each submenu as a setting showing its
  choice ("Session List: Group by", "Sidebar: Owner", "Session List: Sort
  by", "Session List: Archived", and "Session List: Property visibility: …" for each field), running the menu's handlers.
  Shared projects have **Show more projects** for another page and **Retry shared
  projects** after a failed request. Owner choices follow the backend's sharing
  configuration, including when the frontend runs on localhost.
  Without the grouping flag only Owner and Archived are offered
  (`web/src/shell/Sidebar.paletteCommands.test.tsx`,
  `tests/e2e_ui/sessions/test_quick_pick_palette.py::test_quick_pick_switches_the_session_lists_display`).
  Created ordering keeps sessions newest-created first as messages
  arrive;
  requests, pagination, and project folders use that order too. Switching order
  clears the cached rows and shows loading while session timestamps refresh,
  including project folders, pins, and Archived. With the flag off,
  sessions always use Updated regardless of the saved preference. Sessions shared
  with the viewer get their own "Shared with me" section above Sessions, without a
  per-row people icon. Status groups are Needs attention, Unread,
  Working, Draft, and Done. Working stays visible with muted “No sessions” text
  when empty. Starting or running sessions enter Working immediately; idle must
  last 10 seconds before they leave it. Errors and approvals bypass that delay.
  Background work of a native Claude or Codex session keeps it in Working, and
  a prompt its turn waits on in the terminal puts it in Needs attention; see the
  `working-status` rules in [Native harnesses](./native-harnesses.md).
  This only affects grouping, and existing hover/rename holds still apply.
  Harness groups sessions under alphabetically ordered harness names (such as
  Claude Code, Codex, and Pi), including custom agents using the same harness.
  Sessions without harness information appear under Unknown harness; pins stay separate.
  Created and Updated group by their respective date, independently of ordering,
  with the Created/Updated prefix only on the first date section, followed by
  headings such as “Yesterday” and “Earlier”. Environment metadata shows an icon
  with its label available to screen readers. Branch also resolves the workspace's
  checked-out branch when none was recorded at session creation, without hovering.
  All groupings replace
  Projects, Shared and Sessions with titled groups; the first group's header takes
  the Projects header's place. Select sessions sits beside the filter and selects every list below it at once. Behind
  the `sidebar_grouping_ui` release flag, on by default; with
  `OMNIGENT_FEATURES=-sidebar_grouping_ui`, the Sessions header keeps Owner and Archived controls and the tooltip keeps its plain layout.
- `mobile-drawer-swipe`: on phone layouts, swiping left on the open sidebar
  drawer or the dimmed chat strip beside it drags the drawer shut. In docked
  wide-mobile layouts, the gesture can also start within 24px on the content
  side of the divider. Lifting past a third of its width, or after a quick flick,
  closes it; a shorter drag springs back. List scrolling, row taps, long-press
  reordering and horizontal scrollers keep their own touch handling.
- `session-overview`: behind the `session_overview` release flag (off by
  default), the desktop chat header shows the session cost as a `$x.xx` chip
  beside the right-panel toggle, styled as selected while the card shows.
  Clicking it shows or hides a **Session overview** card
  with the session cost, each model's cost and the total tokens, which then
  leave the desktop Agent info popover. Windows at least 1280px wide with the
  workspace collapsed and chat in view dock the card open beneath the chip;
  closed there by hand, it stays closed on that device, including after a
  reload, until the chip opens it again. Other layouts open it as a popover
  from the chip. Mobile keeps cost in Agent
  info.
  When the session has sub-agents, a **Sub-agents** list names each direct one
  with its cost, including its own sub-agents; an unpriced one shows no cost.
  A Claude sub-agent shows its Claude session's transcript estimate as `~$x.xx`. The
  Agents list and graph show the same costs beside each agent.
- `spaces`: with the server's `spaces` feature on, a session's side panel
  shows the spaces linked to it as tabs, and **New → Space** adds one (except
  below edit access or in a read-only sub-agent session, where the linked
  spaces still show); with it
  off none of this appears. A tab can fill the screen, leaving only the space
  and its **Open session** button. Full screen never changes the left sidebar:
  open or closed, it stays that way when a space fills the screen and when it
  returns. Two remembered modes, kept in this browser, decide how a space opens.
  A space opened from the Spaces page, its pin under **Spaces** in the sidebar,
  or a space link (new tab or in-app) uses the mode last chosen for that space,
  and fills the screen if none was chosen. A plain click on this server's space
  link in a chat message opens it in the app, the desktop app included; a
  modifier click or a copy keeps the link's own URL
  (`ChatMarkdown.externalLinkFallback.test.tsx`). Opened from the Spaces page or a pin,
  the page stays while the space's session is looked up (the row shows a
  spinner), then the session opens with the space loading in its own place: the
  side panel, or the full-screen space area. On a phone, where a space fills the
  screen, the space's own page opens at once and shows the wait. A session whose panel shows the space
  uses the mode last chosen for that space in that session, and opens it docked
  if none was. Toggling full screen in a session's panel records the choice for
  that space and that session; the Full screen button of a space beside New
  session records it for the space. A `?space=` link (a reload or a shared
  view) shows its full-screen view without recording a choice. A space action that needs a session
  keeps the space full screen: it goes to the linked session, or opens the
  **Create session** menu over a dimmed page, and the session created there is
  linked to the space and gets the action. On a phone, the session header has a
  button that opens the space the session last showed (the first, if none), and
  its menu lists each linked space by name. A space opens in a drawer over the
  session; its **Show chat** button returns to the session. The space stays
  loaded behind the chat, so it comes back as the viewer left it; opening another
  space or session drops it. New spaces start on the
  Spaces page's **New** button (also at `/space/new`): describe one, choose the
  host or sandbox, directory and agent its session runs with, and press
  **Build**, which starts that session and opens it with the space beside it;
  or open a template's **Preview** and press **Use template**. Blank is made in
  one click and opens New session, where it is described. Hill climber starts with a target chosen from scanned
  sessions or entered directly, evaluates feasibility and proposes a plan. The
  plan step lists the proposed hypotheses, and the person can add an idea with
  **Add** there. The person can revise the plan or approve it with **Go**, then follow the climb,
  hypotheses and metric series and answer approvals, questions, or blocked tasks
  in **Waiting on you**. KPI keeper starts with a KPI or SLO chosen the same way,
  checks that the metric and its change sources (deploy history, feature-flag
  changes, traffic) can be read, and proposes a watch plan. The person can revise
  the plan or approve it with **Go**, then follow the readings, the detected
  changes and their candidate causes, and answer triage, approval or blocked tasks
  in **Waiting on you**; **Measure now** runs one pass early. In these templates and
  Bug burndown, the session doing the work asks its own question or permission
  prompt: **Show what to answer** lets the space see which sessions wait (Omnigent
  asks first), a waiting task then shows **Awaiting response** and **Answer**, which
  opens that session's own question or approval next to it, and a task whose session
  isn't waiting points to **Open session**. Task-list badges and **Review and
  approve**, **Answer**, and **Unblock** take the person to that task. A separate
  **Conversation** card shows the latest three notes or all notes. **See an example climb** shows a read-only example;
  **Suggest more** and the hypothesis **Add** box propose further ideas. **Pause**
  stops after the current step; **Resume** continues, **Stop** wraps up with the
  best result, and **Climb further** continues a finished climb. Bug burndown
  checks an issue query, proposes a plan, then tracks reproductions, failing
  tests and fix PRs through review. **Find queues** suggests queries from recent
  sessions; suggestion **Dismiss** removes one from the open suggestions, while
  **Use this queue** selects one and **Evaluate** checks feasibility and proposes
  a plan. When an evaluation stops before a verdict, its failure stays on the page after a reload, with **Evaluate again** (**Check again** in KPI keeper and Bug burndown) once it has finished and the target still shows it evaluating. While it runs, or its status has not loaded, these wait. **Pick a different target** (KPI, or queue) is not offered while a target is evaluating. Another editor's evaluation of the same target is not visible to this page, so **Evaluate again** or **Check again** can start a second evaluation while the first runs; Discard stays off while the target is evaluating. **Revise plan** sends feedback before starting; **Go: start the
  burndown** approves the plan and starts the loop. **See an example** opens
  read-only sample data and **Leave example** returns to
  the picker. The person answers blocked bugs, approves behavior changes and
  issue comments, and decides whether to merge. **Delete this queue**
  deletes a pre-start queue after confirmation. **Pause**, **Resume**, and
  **Stop** control the queue and its schedules; **Check for issues now** requests
  a check without waiting for the next scheduled pass. A copied running queue
  offers **Resume** to adopt it locally without controlling the original; a
  finished queue offers **Resume queue** to continue work.
  `web/src/spaces/templates/bugBurndownTemplate.test.ts` covers these controls.
  With `workspace_sidebar_v2` on (desktop, not a touch client), each space shown
  beside the session is a tab of the tabs sidebar: a space link, a pinned space or
  a request opens or selects its tab and fills the window as here, closing the tab
  hides the space from the session, and the New tab page lists **Space** (New
  space) and the spaces the session can show. A space's toolbar renames it in place from its name, and has **Comments**
  (where **Address all** sends the open comments to its session; below the `md`
  breakpoint the comments stack under the space, with a **Close comments** control
  that returns focus to **Comments**), **Share** (only where
  the server offers space sharing; the bundled SQL store doesn't yet), and a **⋯** menu with
  **Space details** (for a space made from a template, a **Made from** row names the template
  and who published it, or "A template" where the space was made before those were recorded; a
  copy keeps its original's row, and beside a session the row appears once the space has been
  read), **Create automation** (for viewers who can edit it: New automation
  opens over the space, filled in from the revision's `automation`, or a generic refresh,
  with the space's name and ID added to the prompt), **Make a copy** (for a published
  space: a copy the viewer owns, with its data if they check **Copy its data too**) and
  **Delete space**. A space's own `navigation.newAutomation` opens the same dialog in
  place, whatever `display` it asks for.
  A space's collections are shared, or per viewer (`collection_scopes`): in a
  per-viewer collection each viewer, even one who can only view, keeps their own
  records, which no one else sees and a copy never takes.
  A space is shared **as a space** (Can view, Can edit, Can manage) or **as a template**
  (Can use); the mode is set when the space is made and cannot change. A template's share
  dialog offers **Copy template link** (`/space/template/<id>`). Under the read-only sharing
  modes (`read_only`, `restricted_read_only`) a template still offers Can use, while Can edit
  and Can manage stay unavailable.
  While a template's newest revision is unpublished, its owner sees a **Template draft** banner
  above the space, with **Preview** (the page with its sample records, nothing saved) and
  **Publish template**, which asks them to confirm the sample data is made up.
  That link's page offers **Use this template**, with a name for the new space, **Start with
  sample data** (shown when the server says it honors it and the template has records;
  unchecked, the new space has none), **Start the space’s session now** (checked by default; unchecked, the viewer
  lands on the Spaces list) and **Preview**. The
  original's data never comes with it. The link's viewers find the template under New space's
  **Shared with you**; the owner finds their own under **Your templates**. A space that asks to
  read the viewer's sessions waits for **Allow** / **Don’t allow** first. Allow is remembered in this browser
  for that space: across new versions of a space the viewer owns, and for the current version of anyone else's;
  **Space details** lists **Ask again** to forget it. A space that navigated itself stops with **Reload space**.
  With that allowed, a space can show which of the viewer's sessions wait for an answer
  (the ones the Inbox lists under Awaiting response). Its **Answer** button opens the
  session's own question or approval card in a popover beside it (a sheet along the bottom
  on a phone); answering there updates the session, the Inbox and the space at once, and an
  answer given elsewhere closes the popover. Where was I shows **Awaiting response** and
  **Answer** on its session cards, and on sessions in task rows and among the other sessions, while live status is on.
  The Spaces page lists the viewer's spaces and, with sharing, a **Shared with you** section
  (where the server can't list shares, the shared spaces the viewer has opened); each
  row's **⋯** menu has **Rename**, **Pin to sidebar** / **Unpin from sidebar** and
  **Delete space**, as the viewer's access allows; the confirmation says it can't be
  undone. A space nothing has built yet is a **Draft** row (**Resume build** reopens its
  build, **Discard draft** asks first and is also final). The × on a space's tab is named **Hide from this session**. It takes the space out of
  that session's side panel for the viewer only; the space stays linked for others who
  show it there. A hidden space comes back from the panel's **Open new** menu or the
  session header's **Show space…**, both marked **Hidden** when hidden, and from the
  Spaces list or a `?space=` link, which shows it in that session again.

## How to get to it (user POV)

With the server's `space_owner_cache` feature on as well, a published space's
live records push to the panel over `WS /v1/spaces/{app_id}/updates`: the panel
subscribes with its revision and the collections it shows, gets a snapshot of
each collection's first records, and then receives a coalesced `changed` frame
for each burst of writes, scoped shared or viewer, with a snapshot frame again
for a collection with too many changes for one frame. Writes the panel sends
itself push back without a re-read. Sockets reconnect (4409, with the space's
routing key) when the serving process changes or at a lifetime bound, close
with 4404 while the feature is off or the space is gone, and close with
`revoked` then 4403 when the viewer's access ends; 4429 refuses a socket past
the viewer's or the space's cap, where the panel falls back to re-reading on
its own. A subscribe naming a revision a republish replaced closes with 4412,
naming that revision; the panel subscribes again once it shows the published
one. With the feature off, sockets are refused at connect and the panel
polls its collections as before.
To drive it, run the server with `OMNIGENT_FEATURES` including `spaces` and
`space_owner_cache`. For one server with exclusive storage access set
`owner_cache_single_process=True`. Custom providers can return true from
`writers_publish()` once legacy writes drain and all commits reach the owner.
Without that guarantee the server closes with 4404 and clients keep polling.
Show a published space beside a session and watch its `updates`
socket in the browser's network panel while records change; publish another
revision to see the panel reconnect and resubscribe with it. The socket cases
in `tests/server/routes/test_spaces_owner_cache.py` and
`web/src/spaces/host/spacePushSocket.test.ts` drive each close code without a
browser.

- Factory Lead or role chat header → **View board** opens the project's board.
  It is icon-only on phones; ordinary chats do not show it.
- For an opted-in Factory project on a ticket-capable server, open
  `/projects/<project-name>`. An owned project takes precedence; otherwise the
  name must identify exactly one shared project. Shared sidebar links include
  `?projectId=<project-id>` so projects with the same name open the selected
  shared project rather than an owned namesake. Ticket links preserve that id.
  Shared boards remain accessible when personal session boards are disabled;
  the server still checks access to the selected project on every request.
  Select a ticket card to open `?ticket=<ticket-id>`, search tickets from the
  board controls row, or choose **New ticket**. The same row holds view navigation
  and, beside **Group**, the **Filter tickets** funnel. Its menu filters by
  up to 100 **Owner** selections (**Yours**, other owners, or **No owner**) and
  **Ticket action** (**Needs you** or **Needs input**);
  with nothing checked the board shows every ticket, and **Clear filters** unchecks
  them all. In the phone layout the menu lists both categories in place.
  In the ungrouped board, Editors can also choose **New ticket** from the empty
  first lane on desktop or a phone; Viewers do not see that lane action.
  When available, select **Total spend** to open its seven-day
  UTC breakdown and collection notices; Escape or clicking outside closes it.
  On an owned project, its chevron menu offers **New session**. Shared projects
  allow ticket creation for Editors but do not offer personal session creation.
  Edit the title in place, change the stage from its picker, and follow linked
  sessions from ticket detail. In narrow layouts, role and linked-session rows show
  the status on the name's line, with the description below. Wide layouts use name,
  description, and right-aligned status columns. **Needs response** means a real
  question or approval is waiting; **May need input** means a wait
  inferred only from the terminal. The session that raised the ticket's open
  question shows **Asked you a question** when the question waits on the viewer,
  and **Asked a question** otherwise, unhighlighted. Its own wait or other status
  (such as Error, Disconnected or Loading) replaces that label. The question is
  answered on the ticket. Clicking the whole row opens the full session
  page at every screen size; browser Back returns to the selected ticket. A
  `?ticket=<ticket-id>&chat=<session-id>` URL opens the project side pane; Escape or
  **Close** returns to the ticket. The link button
  copies the ticket's URL. Long labels stay on one line, with the full text on hover or
  focus. Editors use **+** after the labels to open a checklist with separate key
  and value columns; long values show their full text on hover. Checking or
  unchecking adds or removes a label. Arrow keys move between rows; Enter or Space
  toggles them. **+ New label** opens a required **Key** and optional **Value**,
  with **Add** and **Cancel**. Enter in either field adds the label; an existing
  key shows a replacement note. Escape cancels the form first, then closes the
  picker. The 20-label limit and server permissions for protected labels still
  apply. They pick the role from **Assignee**. The person an open question waits on answers it
  with **Reply**, or with a choice button when the agent offered choices. Related tickets open in the panel, and file paths
  in the description open in the Lead's session when the viewer can read it.
  Under **Pull requests**, each linked PR opens on its code host and shows its
  Draft, Open, Closed or Merged state with conflict and CI pills once GitHub
  answers; **Show older pull requests** loads earlier links. Editors choose
  **Attach PR** in this section (also available when it is empty), enter the pull
  request URL, then choose **Attach** to save it or **Cancel** to discard the URL.
  Choose **Expand** for more room, then **Restore** to return to the side panel;
  unsaved title, description and comment drafts survive both actions. Expanded
  panels at least 900 px wide show properties in a separately scrolling column;
  narrower panels and phones use one column.
  The **Board** breadcrumb returns to the board. Editors can **Reopen** a ticket
  in any end stage to move it to the first active stage; the stage picker lists
  end stages under **Finish as**. A finished ticket's properties show when it
  entered its end stages, and reopening clears that. Several end stages fold
  into one **Finished** strip that opens them together, cards in a cancelled
  stage are muted, and Editors change stages, end stages and their Done or
  Cancelled outcomes from **Edit stages** at the right of the board controls row
  or in the project menu. Both entry points also set each stage's color and icon
  and, for the owner, the **Review stage**. The project
  menu's **Edit mandate** (owner and Managers) opens the project's mandate on
  **Write**, beside a rendered **Preview**, and **Save** stores it; a long
  mandate shows its size against the 32,000-byte limit. Everyone else who can
  read the project gets **View mandate**, a read-only rendered view, so a shared
  Viewer's ⋯ menu holds only that item, plus **Files** and **Team** on phones.
  On the board, owners and Managers see **Write a mandate** for an empty mandate
  once setup is known to be hidden and no setup run is underway. While setup
  runs in the Lead's chat, the board shows "Setup in progress" instead; a
  refused setup send ends the run and brings the setup prompt back.
  With beta available, agents' proposed
  replacements show above it under **Proposed changes**, each as a line diff
  against the current mandate with hidden characters spelled out as ⟨U+…⟩ and
  counted in a warning; the owner and Managers **Accept** one to make it the
  mandate (not while edits are unsaved) or **Reject** it, and others only read
  them. If the proposals fail to load, the alert's **Try again** reads them again
  and lists them. Proposals still listed after an Accept are marked as predating
  it and can't be accepted (`web/src/projectHome/FactoryMandateDialog.test.tsx`).
  When a session proposes again, the server resolves its earlier waiting proposal as
  replaced, so only the newest is listed and counted, and the owner has nothing to
  reject. One an older server still lists as replaced is left out too.
  While proposals wait, the owner and Managers see their count on the menu's
  **Edit mandate** and on Rules → Mandate's **Edit mandate**, and a dot on ⋯; the
  count re-reads every minute and clears as each one is accepted or rejected.
  Agents can read open proposal ids and times through `project_get`, with `yours`
  marking their own; accepting a session's proposal, with or without edits, or
  rejecting it sends that session an automatic outcome notice.
  They also see a board notice to **Review** waiting proposals.
  When the Lead proposes one, its reply carries a `factory-mandate-proposal` block
  (`{"id": …}`, format in `web/src/lib/factoryFences.ts`) that its chat draws as a
  **Mandate proposal** card. The card loads the text by id from the session's own
  project, shows it rendered with **What changed** (not for a first mandate), and
  lets the owner and Managers **Accept**, **Edit** then **Save as mandate**, or
  **Reject**; others read it. It reads Waiting for review, Replaced by a newer
  proposal, Accepted, Accepted with edits (pointing to Edit mandate), Rejected, or
  No longer waiting; once resolved, replaced included, it offers no actions and its
  text folds under **Proposed text**. An edit closed because the proposal was
  replaced or resolved elsewhere offers **Copy your edits**. Outcomes are kept 30
  days. An invalid block, or an
  id unknown to the project, stays a code block, and the `mandate_propose` call
  stays a tool row
  (`web/src/components/blocks/MandateProposalCard.test.tsx`). Resolving it in either
  place updates both, and coming back to the chat re-reads it, at most every 30
  seconds, so another viewer's outcome or a newer proposal shows.
  A Lead's `factory-work-rules-proposal` block (`{"id": …}`, same format module)
  shows why a work rules change needs the owner and **What it changes**. The owner
  can **Accept**; the owner and Managers can **Dismiss**. A stale proposal says the
  rules changed, disables Accept and asks the Lead to propose again. Resolved cards
  show Accepted, Dismissed or Replaced by a newer proposal; a 404 shows Unavailable
  (`web/src/components/blocks/WorkRulesProposalCard.test.tsx`). A proposal nobody
  resolves expires after 90 days and then shows Unavailable.
  When the Lead finishes setting up the project, its reply can carry a `factory-team`
  block (`{"title"?, "roles": [{"id", "summary"}]}`, same module) that its chat draws as
  a team card: a row per role with its current name, avatar, harness badge and the
  block's one-line summary, which wraps in full. A row opens the role in Config →
  Agent teams: to edit for the owner and Managers, and read-only for other viewers.
  There, **Back to {chat}** returns to the chat that showed the card, side panel
  included. A retired role or one without a session says so on its name's line. An invalid block, a role not on the session's project's team, an
  unreadable team or a project without beta stays a code block
  (`web/src/components/blocks/FactoryTeamCard.test.tsx`).
  A Lead's `factory-question` block (`Question:` and an optional `Suggested answer:`
  line) shows as a question card (`web/src/components/blocks/FactoryQuestionCard.test.tsx`).
  While the newest reply ends on one, the main and side-chat composers get an accent
  outline and a "The Lead asked a question" tray, which clears on send or when a newer
  reply ends without one (`web/src/lib/factoryReply.test.ts`). An empty composer, but
  not a grid cell's, is pre-filled with the suggested answer, muted until edited; it is
  taken back if the question closes unedited. While a composer that can answer shows the
  tray, the question's card in the reply is a "Question" stub. If the composer doesn't hold
  the suggestion, the tray shows it with **Use this**, which sends it and leaves any draft
  alone, and comes back if the send fails; a `/` or `!` command gets no **Use this**. A
  read-only viewer, a sub-agent's chat or an answered question keeps the card in its reply
  (`web/src/components/chat/SideChatPane.test.tsx`, `web/src/pages/ChatPage.composer.test.tsx`).
  For the owner and Managers of a beta project, the newest reply's waiting mandate
  proposal, then its last team, pin at the end of the main chat and side chat, above the
  composer. Every copy of a pinned card in the chat's replies, older ones included, keeps
  a stub with only the card's name; an edit open on an older copy moves into the pin. A
  proposal has one open edit: **Edit** on another copy moves it there, text and all. The
  proposal stays pinned until it's accepted, rejected or replaced; the team card's X
  unpins it, remembered per chat in the browser, and brings every copy back. Once the
  owner sends a newer message, the cards go back in place, and an open edit returns to the
  reply it was pinned from (`web/src/components/blocks/FactoryCardPins.test.tsx`).
  Lane headers show each stage's color, icon and, on hover, its instructions. Editors
  drag a card to another lane to move it (the ticket's Stage picker stays the
  keyboard way). **Collapse** shrinks a lane to a strip, remembered per project;
  lanes collapse only by hand, and the row scrolls sideways when lanes overflow.
  Phones show one stage at a time
  from tabs that remember the last one. Dragging, collapsing and phone tabs apply
  to the ungrouped stage columns; the Owner-grouped view keeps its stage grid.
  Managers, the owner included, choose **Share** in the project's ⋯ menu, or
  **Share** in Config → Ownership & access, to grant, change or remove access.
  That Config section lists people and permission levels in a bounded, scrolling
  box; **Load more access** loads another page. Losing Manager closes the dialog for good
  (`web/src/projectHome/FactoryTicketBoard.test.tsx`).
  Choose **Files** to create folders, upload and open a document, download it,
  move it by folder path, or confirm permanent deletion. Folders, files and links
  share compact rows with single-line names and full-name tooltips. Select text or PDF
  text to comment; resolve, reopen or reply beside the preview. Toggle Comments,
  reopen the file or refresh to check unsent new comments and edits. Removing a
  folder keeps its files and subfolders and returns to its parent. Tickets and
  the new-session composer opened from Files return to that folder on close;
  choosing **Files** dismisses the composer. Ticket attachments use the same
  preview and retain an unavailable history row after their file is deleted.
  In Files choose **New → Link…**, or choose **Add link** in Ticket →
  Attachments. Enter an absolute HTTP(S) URL and optionally a name, then
  **Add link**. Choose the name for compact details or editing, and the adjacent
  external-open icon to open the site. The ellipsis menu offers
  Editors Rename, Move and Delete. Viewers see opening only. Links do not preview
  destination contents or discussions in the app. If an older server refuses
  link creation, the draft stays and link creation is disabled in both places;
  New → Folder…, Upload and Upload file remain available.
  On desktop personal project boards, dismiss the
  floating new-session composer with its toolbar **Close** control or Escape;
  dismissal returns to the board without starting a session. Phones use the
  existing full-screen composer.
  Personal project boards show one card per session family by default, in its
  most urgent member's lane with an "N nested" note. Turn on **Cards for nested
  sessions** in Settings → General → Projects (per device, off by default) to
  give each nested session its own card in its own lane, naming its family head;
  open boards regroup at once (`web/src/projectHome/projectKanban.test.ts`,
  `tests/e2e_ui/sessions/test_project_kanban_nested_cards.py`).

- For an opted-in Factory project with automations on, choose **Automations** in the
  board's tool rail (`?tool=automations`), or on a phone open the project's ⋯ menu and
  choose **Automations**. The panel opens beside the board on desktop and full-screen
  on a phone, and the board stays mounted. With `automations_v2` on, choose a row to
  open its automation's page. An owner's row opens its ⋯ menu for **Run now**,
  **Pause** or **Resume**, and **Edit**, which opens that page (the Automations list
  without `automations_v2`); delete from the page. A shared
  row has no menu. With no automations, the owner sees
  **New automation**, which opens setup with this project chosen. The entry is
  absent when automations are off or the server does not file them under projects.

- For answering a session's waiting prompt from a space, with the `spaces` feature on, make a
  space from the **Where was I** template, run a scan, and press **Show live status**; choose
  **Allow** when it asks to see your sessions. A session card whose session waits for you
  shows **Awaiting response** (from the space's own poll) and, when Omnigent has the session
  loaded, **Answer**. **Answer** opens the session's own question or approval card beside the
  button (a sheet on a phone). Its buttons take a mouse press only once the popover has been
  still for a moment; answering there updates the session and the Inbox at once, and the
  popover closes once the server records it, or when it's answered in the session or Inbox.
  Its **Close** button, Escape, a click outside it, or going back into the space also close it,
  leaving the prompt waiting. Browser coverage:
  `tests/e2e_ui/spaces/test_space_pending_input.py` answers a question and an approval from
  the space and checks the Inbox and the waiting hook, then the reverse from the Inbox.
- For ⌘K session actions, open a session you own and press Cmd/Ctrl+K, then
  type an action such as "rename session" and press Enter. With
  `quick_pick_palette` on, type "go to session" and press Enter to switch
  sessions, or Escape to return to where you were.
- For UI feature overrides, search ⌘K for **Override UI feature flag…** or
  click the amber header flag. If QuickPick is off, search the old palette for
  **Enable feature preview: new QuickPick command palette** first.
- For the open screen's ⌘K actions, with `quick_pick_palette` on, press
  Cmd/Ctrl+K in a conversation and type "fork from latest" or "scroll to
  newest"; on a canvas with a conversation open, type "close conversation";
  in an open grid, type "rename grid".
- For siblings, open an owned active session's sidebar kebab, right-click menu,
  or header menu and choose **Add nested agent**. Mobile row/header menus offer
  the same action. On desktop, Cmd/Ctrl+Alt+A opens **Add nested agent** for the active
  session. Select a host in the composer and send the first message.
  Server admins configure the available targets under Settings → Admin → General →
  **Nested agent destinations**.

- To move a conversation from the browser to the desktop app, open its link
  (`/c/<id>`) in a desktop browser while the app is running and connected to
  that server. The first time, a toast asks **Open conversations in the
  Omnigent desktop app?**; **Open in app** opens it there and makes later links
  move on their own. Turn it on or off under Settings → General → Conversation
  links → **Open conversations in the desktop app**. Links to a file or to
  Canvas stay in the browser. On a Databricks account's shared host, which
  serves several workspaces, the address's `?o=<workspace id>` picks the
  workspace: the app opens the conversation there if it is connected to that
  workspace, and otherwise (or when the address names none) the conversation
  stays in the browser.

**Pop out a session (desktop layouts):** open a session's header ⋯ menu, or a
sidebar row's menu or right-click menu, and choose **Open in new window**. A
browser opens a 960×820 popup on that session; it keeps the desktop layout and
starts with the sidebar collapsed (the sidebar toggle reopens it). A blocked
popup shows a toast asking to allow pop-ups. Browser pop-outs stay in the browser
even when automatic desktop handoff is enabled. The desktop app opens another app
window on the same server instead of the system browser; that window doesn't
replace the main window's saved size and position. Choosing it again for a
session that's already popped out brings its window forward. Mobile viewports,
the iOS/Android apps, embedding host pages, and desktop builds that predate the
feature don't offer it.

**Session grids (desktop only):** with `grid_sessions_display_ui` on (the default), open a
session, and drag another sidebar row over it. Hover **Split left/right/top/bottom**
to preview, then drop. Split a remaining full-width or full-height pane again
to reach three or four panes. Alternatively, use a row's menu or right-click
menu → **Open in grid** and choose the pane and direction. Each pane has its own
transcript and composer, whose action row shows the session's host, permission mode and
model/effort picker; terminal-capable sessions have a Chat/Terminal switch in
each cell header. The shortcut ⌘/Ctrl+Alt+\ switches
only the active cell. Choices survive reloads and follow the session into full
screen; drafts and terminal connections survive view changes. A managed session
whose sandbox never started shows its saved first message as **Not delivered**
in its cell too, with **Copy message to new session**.
Render failures in one chat or terminal show **Try again** in that view while
cell controls, the other view and neighboring sessions stay usable. Clear the
fault and retry to recover.
Shared-session terminals are read-only for non-owners. One shared Workspace panel follows the active cell. Open the session full screen
for additional controls; close a pane to expand its neighbor. Closing down to
one pane returns to `/c/<id>`. Reopen saved grids in **Grids**, above Projects and Pinned, or use
their `/grid/<id>` URL on the same desktop browser. All sessions in the open grid
are highlighted in the sidebar. Mobile-width viewports, touch-primary devices, and
the iOS/Android apps hide grid menus and saved entries; grid URLs show a desktop-only
message without changing saved grids. Narrowing an open grid unmounts its cells
and disconnects terminal views; widening it restores the saved layout and reconnects.
The coarse-primary-pointer check also blocks tablets with attached keyboards;
touch-capable desktops whose primary pointer is fine remain eligible.
Double-click a grid title or use
its Rename menu action to edit it inline.
Enter or blur saves; Escape cancels. Grid names persist locally. Click anywhere
in a cell (or focus its controls) to activate it: its outline and inverted header
identify the session shown in Workspace. ⌘/Ctrl+Alt+Shift+] / [ activate the
next / previous cell and focus its terminal or composer. The grid header and window
title show the grid's name or its sessions' titles. The grid header button
(⌘/Ctrl+Alt+] in a browser tab, ⇧⌘B / Ctrl+Shift+B in the desktop app) toggles the shared panel, and ⌃1–9 (Alt+1–9 on Windows/Linux) shows the active cell's Nth fixed tab; it spans the full app height beside the grid header and cells. Its width
is saved per grid and stays fixed when switching sessions; the header shrinks
with the cells when the panel opens.
Files, tabs, and unsaved edits remain session-specific. Maximizing Workspace
fills the grid area, including its header. Drag a cell titlebar onto another cell
to swap positions. With exactly two sessions side by side, drop a titlebar
near the whole grid's top/bottom edge to stack them. When stacked, use the
left/right edge to place them side by side, including along the dragged cell's
side. Only edges that change orientation appear; their preview spans the grid.
The center swaps positions and Escape cancels the preview.
Alternatively, focus the title and press Space, choose a cell with the arrow keys, and
press Space again. Escape cancels. The sidebar's Delete grid menu action forgets
only the grid, leaving sessions untouched. Unknown local grids show a recovery link.
Grids wait for account identity; if it is unavailable, use Reload to retry.
Failed sends restore text and supported attachments unless the cell has a newer draft.
Quoted replies recover as serialized text.

**Import:** open Settings → Import sessions, or choose **Import your recent
sessions** on the empty landing. The X beside the landing button dismisses the
suggestion and keeps it hidden after reload in this browser; Settings → Import
sessions remains available. Choose a machine, harness, and recent count
or session ID. If no machine is online, the pickers are replaced by the command
to run on the machine you want to import from, `omnigent host --server <url>`
with this server's address; a deployment can replace it with its own connect
command. The pickers return once a machine is online. After starting, go Back to
the session list; its heading shows progress and links back to Settings.
Imported sessions appear in the normal list, except Codex threads archived in
Codex, which land in Archived, so the list can show fewer sessions than the
import count.
While the run is going, the panel shows a count such as "Importing 7 of 20…", and
each session is added under "Newly imported sessions" as it is saved. The summary
then reads, for example, "Imported 12 · 2 failed", "Nothing new to import", or
"Imported 3 · stopped early" when the run stopped early; sessions saved before the
stop are kept. Each session that could not be imported has its own row under
"N couldn't be imported", with its reason, harness and session ID and, when the
server gives them, a Details disclosure showing the code and error id. Sessions
with no history are not failures: they sit under a collapsed "N sessions skipped:
no history to import" notice, one line each, and are not retried.
"Retry failed (N)" counts only failures a re-run can fix without any change on
your side. If none qualify but the whole import stopped on a retryable error, such
as a dropped connection or the time limit, the button reads "Import again".
Otherwise there is no button: the reasons on the failed rows and any fix commands
on the error banner say what to change first. Retry needs an online machine,
re-runs the import, and skips sessions already imported. A whole-import error
shows its message, any copyable fix commands, and Details when known.
On phones, the progress link opens the Import panel directly; its header arrow
returns to the Settings menu.
For a local Pi session, the CLI also accepts
`omnigent import --harness pi --session <id> --server <url>`.
For a long Claude Code session, `omnigent import --harness claude --session <id>
--full-history` keeps the turns before each compaction, and a resume starts from
the latest summary and the turns it kept. Past the import caps it keeps the last
compaction onward and says so.
Open the imported session and choose a host and working directory to resume it,
then continue from Chat or Terminal.
From a script, `omnigent host attach <session-id> --workspace <dir> [--host <id>]`
does the same on an online host.

**Sidebar row:** hover a row and open its menu, or right-click the row. On a
non-touch desktop with a sidebar narrower than 320px, hover opens actions in an
adjacent panel. Keyboard users Tab through the inline actions as usual. Both
menus offer pin, copy link, fork, rename, mark as unread or read, create automation (when
automations are on), Move session, archive or unarchive,
and delete. Copy link copies the session's full link and confirms with a "Link
copied" toast; if the clipboard refuses, an error toast shows the link to copy by
hand. With `quick_pick_palette` on, ⌘K's actions for a session (⌘↵ on its row)
offer it too. Create automation opens the New automation dialog for
the session; saving files its copy in the automation's project and opens the automation. The
dialog and the automation's page link the session it starts from under Starts
from. Deleting a session an automation runs from asks to Delete both, and leaves
the automation's page for the automations list. With automations off for the
caller, the session is deleted alone and its automation pauses at its next run.
The mobile layout (narrower than 1181px) paints no controls on the row; on a
touch screen at any width, press and hold a row to open the same menu (Pin
included), or swipe it. By default swipe right
archives and swipe left deletes after a confirmation; both directions are
configurable under Settings › Appearance › Touch & mobile.

**Move session:** choose **Projects** or **Nests**, each with its own search.
Nests also offers **Remove from nest**. Drag onto a nest row's center to join;
drop a nested session into the session list above or below a nest to remove it.
Other rows retain pin/custom ordering. Removal targets appear over the sidebar
footer, keeping session rows in place and available as drop targets. While Factory
is available, canonical role rows offer no project/nest reassignment or nest drop
target, and selecting a role row disables bulk filing. Their project display has
no picker; rename and pin/custom ordering still work, but while the row is the
role's current session no menu, shortcut, bulk archive or drag into Pinned pins
or archives it. Factory off uses the normal controls. This does not enforce
family-wide restrictions on ordinary representative rows or change server/API
authority.

**Mute a session:** in the sidebar row menu (three-dot or right-click) or the
project Kanban card menu, choose Mute. In the sidebar, the title dims;
an idle row shows a muted bell in its trailing status slot, while active status
indicators and unsent drafts take priority. A muted
session sends no browser or desktop notifications, shows no unread dot in the
sidebar, Kanban board, or Canvas, counts toward no app badge, and stays out of
the Unread status group and the Kanban Unread lane.
It can still be marked read, but not unread: the menus hide Mark as unread,
bulk Mark as unread skips it, the unread shortcut declines, and its Kanban card
can't be dragged into Unread. Its approvals
and questions still appear under Awaiting response. The mute is yours alone:
collaborators on a shared session are unaffected, and a fork starts unmuted.
Choose Unmute to undo. The item appears only on servers that advertise
`session_mute` in `/v1/info`.
An integration can create a session already muted for its creator by sending
the label `omnigent.muted` set to `"1"` in the create request's `labels`, on
servers that advertise `session_create_mute`; the creator unmutes it as above.
Failed output from a muted automation session is also hidden from Unread;
its failure remains visible on the automation card and in run history.
Automation failures that never created a session keep their separate Inbox cards.

**Mute a project:** in the project folder's menu (three-dot or right-click) or
the project home's menu, choose Mute project. Every session filed in the
project, including ones added later and workers its sessions start, then
behaves as muted above, and the folder header shows a muted bell. A member
session's own menu reads Muted with project; choose Unmute project to undo.
Sessions outside the project, such as one coordinating it, still notify.
The item appears only on servers that advertise `project_mute` in `/v1/info`.

**Wait for background work:** Settings → General → Notifications →
**Wait for background work before notifying** (off by default, saved per
browser). While it is on, a turn that ends with background work still running
(the row's grey terminal icon: a background shell, agent or MCP task, or a Codex
goal) raises no notification, adds nothing to the app badge, and shows that icon
instead of the unread dot. Once the work ends, the dot appears and, after the
usual 10-second settle, one notification. Resuming the session, its runner going
offline, muting or archiving it, or reading it drops the held notification.
Mark all as read skips a held session, as it skips a running one.
Sub-agents and async waits already show the session as running, so their parent
never notifies early. Approvals, questions, failed turns and Mark as unread
notify or show as before. Turning the setting off releases held notifications.
This browser-local hold applies before either browser or desktop delivery. It is
independent of Settings → Notifications in the macOS desktop app, which decides
whether the focused active conversation notifies and configures its native sound.

**Project folder:** right-click its header or open its three-dot menu, then
choose Rename project. Start typing as soon as the dialog opens. Or double-click
the folder's name (not its chevron) to edit it in place: Enter or blur saves,
Escape cancels, and the dialog remains the place to change its emoji. Copy link
in the same menus copies the project's full link, which carries its ID, with the
same toasts. Delete project
archives every session in the folder; when any of them has an agent working,
awaiting approval, or running background work, the dialog says how many and
that deleting stops them, then asks again with Delete anyway.
For a Factory project with tickets, it also asks before permanently removing tickets
and their activity. Both confirmations precede any session changes. After sessions
are archived, ticket cleanup reports progress in bounded batches; an error keeps
the dialog open for retry. Cancelling before cleanup starts leaves data unchanged;
closing after a partial failure keeps the changes already completed.
With `quick_pick_palette` on, open a session filed in a project, press
Cmd/Ctrl+K and type "rename project" to open the same dialog for its project.
Type "move project" there for the folder menu's Move choices (greyed at the
list's edges and while the order loads or saves), or "sort projects", "expand
all projects", "collapse all projects" and "select sessions" for the Projects
header's actions, which ⌘K offers whenever the header does.

**Project folder sessions:** expand a project with more than five sessions,
then click Show more under its rows. Opening one of its older sessions from
the ⌘K / Ctrl+K palette or a link also lists down to that session, once the
sidebar has loaded it. To change the count or list every session instead,
use Settings → Appearance → Sidebar. Opening a session never opens its folder:
a collapsed folder holding the open, unpinned session lists that session and
its family under its header until you open another session, so nested agents
stay reachable; a family you collapsed stays collapsed. With desktop nested
agents in the session title, the collapsed folder holds only the family head,
highlighted for its open nested agent, with a +N count. Moving a session into a
project still opens that folder. Folders keep listing your sessions while the
sidebar retries `/v1/me`. A folder whose fetch fails shows "Couldn't load
sessions." with Retry below any rows it already lists, instead of "No sessions".

**Pinned section drag:** drag a pinned row onto another pinned row to reorder
the Pinned section, or drop an unpinned row onto a pinned row to pin it into
that slot: the line marks whether it lands above or below the row. Release it
just below the last pin to pin it at the bottom. Only standalone sessions and
family representatives can be dragged to pin or reorder a pin. With
`quick_pick_palette` on, open a pinned session and press Cmd/Ctrl+K for Move to
top of Pinned, Move up in Pinned and Move down in Pinned, each offered only
where it would move the pin and making the same write as a drop.

**Custom order:** with `sidebar_grouping_ui` on (the default), drag one of your sessions onto
another row in the same list, project or group and release it; a line like the
Pinned section's marks where it lands. Move up and Move down in the row menu or
right-click menu do the same. On mobile, press and hold a row in the sidebar
drawer, then drag it. Ordering → Custom in the filter menu keeps the order shown.

**Bulk selection:** select several rows in the sidebar, then use the selection
actions (mark as read or unread, archive, unarchive, delete). Deleting sessions
automations run from names those automations and deletes them first.
With `quick_pick_palette` on, ⌘K offers Select all sessions and Deselect all sessions while
selecting, and the selection bar's actions greyed as its buttons are; archiving
the open session from the bar lands where ⌘K's Archive does
(`web/src/shell/Sidebar.selectionPaletteCommands.test.tsx`,
`web/src/shell/Sidebar.archive.test.tsx`).

**Session header menu:** open a session and use the menu next to its title for
pin, fork, export, rename, mark as unread, create automation, add to project,
archive or unarchive, and delete. Pin is hidden on nested members. By default,
clicking the title also renames, and the title's folder tag moves the session
into a project. Settings → Appearance → Sidebar → Nested agents → In the
session title replaces a desktop family's title with a tree menu for switching
members and adding a **New nested agent**. Its row details follow sidebar
Property visibility. The rename shortcut still works, and phones keep nested
agents in the sidebar. Unsent nested-agent drafts stay in the sidebar for
resuming or **Delete draft**, regardless of placement. Sub-agent sessions hide owner-only
actions. On phones, the sidebar toggle has a circular glass surface; host,
harness/model, background tasks, and session actions share the top-right glass
group. Buttons are 44px tall with 20px icons. These surfaces use the shared
React Bits glass treatment with a transparent fill, diffused backdrop, subtle
rim, and soft shadow. Menus and the sidebar use the more strongly blurred menu
variant. Browsers without backdrop filtering receive a solid theme surface.
The header controls sit 16px from the top and sides.
The mobile header omits the session title and fading backdrop,
retaining a Back link for child sessions.

**Desktop Session menu:** in the desktop app, Session → Pin (⌥⌘P), Archive
(⇧⌘A) and Fork Session… (⌥⌘F) act on the open session (Ctrl+Alt+P,
Ctrl+Shift+A and Ctrl+Alt+F on Windows/Linux). They are enabled only while the
session's header menu offers the action, and the open session's sidebar row
shows the same chords on its pin button and in its row menu.

**Rename shortcut:** in an owner-managed top-level session on desktop, press
Cmd+Option+R on macOS or Ctrl+Alt+R elsewhere, including while writing a draft.
With the sidebar open, the session's sidebar row becomes the same inline rename
field as its Rename menu item, text selected, so you can click the next row and
rename again. With the sidebar closed, or the row hidden in a collapsed project
or section, the header title becomes the input instead. Enter or blur
saves; Escape cancels. The shortcut leaves terminals, code editors, and open
menus or dialogs alone. It is listed in Keyboard shortcuts and Settings.

**Message actions:** fork through a specific assistant message, excluding later
turns. The header's Fork action copies the whole session instead. In either
dialog, keep the agent or choose another built-in or custom agent; for a
native target, the dialog also shows model, reasoning effort, and permission
mode pickers. Your custom
agents (installed with `omnigent agent add`, imported in the Create custom agent
dialog, or uploaded by running a session with their spec) stay available until
you remove them.

**Sandbox fork repositories:** from the header menu, sidebar row menu,
right-click menu, or a message's Fork action, choose a sandbox destination. The
repository list appears directly in the dialog with the source's repositories
preselected. Search connected GitHub repositories or paste a repository URL,
choose a branch for each, and remove any repositories the clone does not need.
Removing every repository starts an empty sandbox. The phone header's Fork
action offers the same choices.

**Archive worktree prompt:** archive a worktree session from the row menu,
bulk selection, or header menu; the "Also delete the worktree?" dialog offers
"No, archive only" and "Yes, delete worktree", plus Remember my choice.
The prompt explains that worktrees inside sandboxes or used by other sessions,
including archived sessions, are retained.
Dismissing it cancels the archive. Settings → Git → Worktrees holds the saved
choice only when the server supports cleanup.

**Archive running-session prompt:** archive a session whose agent is working or
awaiting approval from the quick button, row menu, right-click menu,
bulk selection, header menu, or desktop Session → Archive. "Archive running
session?" (or, for bulk, how many of the selected sessions are running) offers
Cancel and Archive; Archive continues to the worktree prompt when that applies.

**Row quick actions setting:** Settings → Appearance → Sidebar → Show Pin and
Archive buttons on session rows. Turning it off removes those buttons from the
row and its narrow hover panel; the session header never had them. On desktop the row menu's
Pin item is shown only while the setting is off (mobile always shows it), and
only for standalone sessions and family representatives.

**Archived settings:** open Settings → Archived sessions, or choose its search
control from Settings search. Search by title or message text, optionally narrow
by project, then choose Unarchive to open a restored session. A direct link to
the search control focuses it. The page is also available in mobile browsers.

**Archived view:** turn on Archived in the sidebar filter menu to show archived sessions in the sidebar. This is separate from the
searchable list in Settings.

**Sidebar filter menu:** with `sidebar_grouping_ui` on (the default), the funnel on the
Projects header holds Grouping, Owner, Ordering, Property visibility and a separate Archived switch. In
Status, Harness, Created or Updated grouping, Projects is hidden and the funnel sits in the same spot on the
first group's header. The Select sessions button sits beside it and selects
project, Shared and Sessions rows together; the Sessions header keeps only New
session. Owner defaults to Me, which lists only owned projects; a picked Owner is remembered. While someone else's shared Factory project is open, the Projects list shows it temporarily with its owner's name and a trailing Show shared pill styled like Needs response. Its tooltip and accessible name are Show projects shared with me; clicking it selects and remembers both Me and Others without opening the project. Others shows shared projects and sessions, and selecting both lists all accessible work. For Factory projects recognized from loaded sessions or cached rosters, owned folders show pinned roles plus roles that need a response or whose session failed as flat session rows, using cached roster summaries for sessions outside the loaded pages. The Lead is pinned by default; unpinning hides it unless it needs a response or its session failed. They update when another client requests or resolves input, or when a role's session fails or recovers. Owned folders keep their own management actions; shared projects keep a read-only link and a separate expand control. Expansion is remembered
per shared project. Its expand control toggles the session list without opening the
project. Expanding a shared folder loads only the role roster, showing pinned roles
(the Lead by default) plus roles that need a response or whose session failed without fetching
session pages. An unpinned Lead follows the same response/failure rule as other roles.
Role and ordinary session rows inside Factory folders share the same leading position,
with no extra label row. With Harness icons hidden, ordinary sessions move left to the Lead's
avatar position without extra folder indentation. Shared role rows carry their identity from the already loaded roster, including
rows supplied by session pages, without an extra settings or session read.
Role rows always show a small role avatar
in the normal icon slot; with Harness icons shown it replaces the session icon and preserves
the existing alignment. Ordinary session icons follow the Harness setting. Pins come from the Team panel; pinned roles without an active
session and retired or removed roles add no row, and pinned roles that need attention appear once.
Coverage: `web/src/projectHome/FactoryTeamPanel.test.tsx`,
`web/src/projectHome/useFactorySessionRole.test.tsx`,
`web/src/shell/Sidebar.sharedProjects.test.tsx` and
`web/src/lib/factoryRolePinPreferences.test.tsx`. Expand all opens owned
folders only; Collapse all closes both owned and shared folders. Hovering a row opens
its tooltip; the repo and PR rows load from the session's GitHub info only once
the tooltip opens, and fall back to the PR the server stored for the session
when the live lookup has none, with its age once that state is over five
minutes old. Its repo, PR number and branch link to their pages on the code host:
the branch only as an open PR's head in the source repository its host names (a fork
PR's fork), and a button beside it copies its name; see
`sidebar-flyout-link-click` in `pull-request-conversations.md` for the PR link's
click. With the flag off, the funnel sits on the Sessions header and
offers Owner and Archived only.

**Team Stop and Start:** in a Factory project, open **Team → Edit team → Lead**.
**Stop** ends the Lead's session process and keeps the session; nothing is archived.
The control still reads **Open session** after Stop because the active session is kept.
The next message, timer or digest for the Lead resumes the same session with its
conversation. A Start request also resumes it. When the session can't resume,
Start opens a new one and a toast offers
**Open previous session**, linked under the deployment's base path. A split
deployment serves Stop from its session plane. Coverage:
`tests/server/routes/test_factory_identity_sessions.py` and
`web/src/projectHome/FactoryTeamDialog.test.tsx`.

**Offline pull requests:** link PRs to a session, then stop its host. Open the
Pull Requests tab from the Workspace rail or composer (desktop and mobile).
On phones, Refresh and Link sit beside Close in the single drawer header;
with multiple PRs, the details header title becomes the back-to-list button.
A single PR opens its stored summary directly under **Pull Requests**, with its
title, status, last sync time and reconnect guidance. Unlink is in the header.
With multiple PRs, the list retains stored titles and status pills; each row
shows **Host offline** (or **Sandbox asleep**) instead of checks and Merge.
Hover or focus that notice
for the last sync time and reconnect guidance. Click a row for its stored summary,
then **All pull requests** to return. The row menu can open, copy, or unlink the
PR while offline; linking needs the host. Reconnect and verify live checks and
merge controls return. Unlink the last PR and verify it stays absent after refresh.
A session not yet imported to the server says so. Older servers retain their
host-dependent unlink behavior.

**Canvas:** choose Canvas in the sidebar, select Main or a project, and click
a session card once. Expand navigation manually to keep it open while switching
cards. Choosing Canvas in the sidebar returns to the selected board.
With `quick_pick_palette` on, ⌘K's Go to Canvas and Go to Usage open the same
pages as the sidebar's links, and are offered exactly when those links show.
Drag the divider to resize, or focus it and use Left/Right arrows to
adjust the split and Home/End to reach its limits. Double-click the divider to
restore the default split. Focus the session to use the full area; Escape
restores the board. Close the session to return to the board. Opening, closing,
or maximizing Workspace keeps the canvas visible. Session focus is independent: Show canvas
restores the board without closing Workspace. Each card remembers whether Workspace is open.
A card's PR link comes from the session list, so it stays while the host is offline; its
tooltip gives the state's age once that's over five minutes old. Sessions the server
hasn't imported yet fill in as it imports them.
On mobile, the top-left hamburger opens the sidebar from the board or a selected
session. Back to canvas returns to the selected project. A Canvas session link
opens the same layout directly. If a session is replaced, for example after `/clear` or `/rewind`,
its replacement opens beside the same board, keeping the board's query and
replacing the old session in history. After `/rewind` its composer holds the
chosen prompt and attachments, as outside Canvas.
The plus button starts a new session in the selected canvas. After sending,
the new session opens beside that board; on narrow screens, Back to canvas
returns to it. Reloading a temporary session before creation finishes returns to
the same board. Open sidebar appears on the board or, when the board is hidden,
in the conversation header. On desktop, hovering previews the sidebar and clicking
opens it. The macOS app uses its existing titlebar toggle, Search, and Settings at
every window width: the desktop app keeps the desktop layout in a narrow window.
On macOS desktop, the board and its controls stay below the window title bar,
including while focusing a conversation or using a narrow window.
Open a Canvas session outside the loaded sidebar pages to see its current host
status and live session updates, including when the app is embedded.

**Reconnect:** in a session whose agent stopped, use the reconnect affordance
in the chat. Its **Clone** tab uses the shared fork form, including the searchable
sandbox-profile picker and source-profile default for participating providers.
The dialog shows the command for this situation (for example
`omnigent host` when the host is offline, or the harness's `--resume` command
when a local session is stranded). In the desktop app, **Reconnect host** acts
directly for this machine or a recognized Arca host; Arca's connect console
asks for confirmation before running, and a failed attempt opens the dialog,
whose **Reconnect Arca** action retries. Success is reported only once the
server lists the session's own host online; otherwise the dialog says the host
is still offline and points to **Switch host** in case Arca came back as a
different host. In a session on an offline Arca host, the desktop app keeps the
composer open: sending starts the same Arca reconnect, the message waits in the
queue as **Waiting for host** without reaching the server, and it sends once the
host is back. In a sandbox session (for example an Arclet) whose host is
asleep, **Reconnect host** in the composer's host menu has the server wake the
sandbox and start the agent without sending a message, in the browser too.
The host status dot in the composer chip and its menu spins while the sandbox
starts and turns green once it is online. A toast appears only when the wake
fails or, after the server answers, three regular host health checks still
find the host offline. Extra checks, such as the one run right after the
server answers, don't count. The checks count only once the server stops
reporting launch progress. If the server reports the launch failed or waiting
on the user, the dot stops and Reconnect host returns. If the server is still
reporting launch progress 5 minutes later, Reconnect host returns without a
toast while the dot keeps spinning on the server's stage.
Reloading during the wake keeps it spinning, with the stage (for example
"Provisioning sandbox") in the chip's tooltip and in the chat. Reconnect host
stays in the menu then, in case that stage never finishes.
Merely opening such a session leaves the sandbox asleep; picking Files,
Changes, or Pull Requests (in the Workspace rail or the mobile session menu)
presses Reconnect host for the user. This only happens for editors, on an idle
session whose launch isn't already running, and does exactly what pressing
Reconnect host does (a pick made while session liveness is still loading wakes
once eligibility resolves for that session). Typing a new prompt past five
characters presses Reconnect host the same way, once per draft, so the sandbox
warms while the prompt is written; a restored draft, a prompt recalled with ↑,
or a command the browser answers by itself leaves it asleep until it is edited
or sent. Those are `/help`, `/context` and `/new`, plus `/mcp`, `/rewind` and
`/permissions` when the session offers them, and a bare `/goal`, `/model` or
`/effort`. Any other slash command (a skill, `/compact`, `/clear`, `/btw`,
`/side`, `/loop`, `/model <name>`) warms it like a prompt, as does any command
typed beside a quote, file or mention. Reconnect host, a Files, Changes,
or Pull Requests pick, the terminal's Resume, and a tabs-sidebar shell tab's
Resume session join one wake per session, including after switching to another
session and back. The Resume sandbox notices (the Changes view, the tabs
sidebar's panels and shell tabs, with their Retry, and ⌘K) share a resume of
their own, so the two groups show their own progress until the server reports
the launch, which every surface then shows. The Files and Pull Requests views
say the sandbox is starting while it runs or the server reports its launch.

**Message recovery:** send the first prompt while a runner is starting, or send
another message after its runner restarts. Also open a sub-agent's conversation
and send a follow-up after its parent runner is replaced.

**Missing workspace, desktop and mobile:** open a conversation whose working
directory is no longer available and choose **Continue in another directory…**
on the error card. The dialog explains the new session and missing files, then
lets you type or browse for an existing directory on a connected host. Optionally
name a branch under **Git worktree** to continue in a new worktree of that
repository instead. Choose **Continue** to open the new session with the copied
conversation. A missing destination stays in the dialog with an error and
creates no session.
The action also appears on an eligible error card inside a Canvas conversation
or side chat; it continues that conversation, including when another parent
conversation is open alongside it.

**Codex compaction on the previous model:** in a Codex session whose turn failed
while compacting on the model its last turn used, choose **Fork session…** on
the error card. The fork dialog opens for that session; pick the model to
continue on. A rate-limit or transient failure shows **Retry** instead; fork
from the session header menu. The action also appears on such a card inside a
Canvas conversation or side chat, and forks that displayed conversation rather
than the main session.

**Mobile:** the header menu and the sidebar drawer offer the same actions; touch
rows leave out their controls, which the press-and-hold menu and the row swipes
described above stand in for. The sidebar and Workspace dividers also follow a finger
drag, not only the mouse.

**Closing the mobile drawer by swipe:** at phone width, open the sidebar with
the header's Open sidebar button or, in the iOS app, a right swipe from the
left edge. Swipe left on the drawer or the dimmed chat strip beside it; past a
third of the drawer's width or after a quick flick it closes on the current
chat, otherwise it springs back. Settings and desktop widths don't use it.
On a wide phone (an unfolded foldable, or landscape), the sidebar docks beside
the chat; drag its right edge by finger or mouse to resize it. Dragging the edge
on past the minimum width closes it, and it reopens at its earlier width.

**Databricks Sandbox and Arclet sessions:** Fork is enabled in the header,
sidebar menus, and message actions, and offers the same destinations as any
other session: connected hosts and each offered sandbox provider. Sessions
labelled `omnigent.host_type: managed` fork the same way. The source's own
sandbox is offered as **Same sandbox** when shared-sandbox support is available;
it keeps the working directory and creates a standalone fork with copied history.
Other sessions' ephemeral sandboxes are omitted, and an offline source cannot
be selected. Older servers keep the fresh-sandbox choices. A fork
of any sandbox session defaults to a fresh sandbox from the source's provider
when the server offers it, otherwise to its reusable online sandbox, then to a
connected host.
**Continue in another directory…** can use a connected host or the same online
sandbox, with an explicitly chosen existing directory; it never offers a new sandbox. The composer's host
menu shows a disabled **Switch host…** item when you have write access.
Read-only viewers retain the existing host menu without switching controls.
Hover or focus a disabled action to read why it is unsupported.
The reconnect dialog also disables Switch host, and Clone wherever Fork is
disabled; directory selection cannot enable either action.
While support is being checked, actions stay disabled: Fork waits only for the
session snapshot, and Switch host also waits for the source host record. If a
check fails, the explanation asks you to reload. A missing or failed source-host
lookup keeps switching disabled while the session stays forkable. Direct dialogs show a loading status without
an action button until the check finishes; supported forms then receive keyboard focus.
If the reconnect dialog is already on Clone when an unsupported result arrives,
it selects Reconnect and explains the restriction.
An open switch dialog closes when switching becomes unavailable and stays closed
if support returns; choose Switch host again to reopen it.

**Move to a new sandbox:** on a session running on one of your machines, open the
composer's host menu and choose **Switch host…**. With managed sandboxes
configured, the host picker lists a new sandbox per provider above your
machines, and preselects one when no other machine is online. Enter an optional
repository URL and branch and choose **Switch host**; the session shows the
sandbox's launch progress and continues there. A message sent while it
provisions waits for the sandbox.

**Stop session:** open the parent's sidebar row menu or right-click the row and
choose Stop session while a side chat or sub-agent is working. On mobile, open
the sidebar drawer and long-press the row. The current-turn interrupt control is
a separate action that leaves the session connected.

**Side-chat lifecycle:** as the session's owner, use **Workspace → + → Side
chat**, type `/side` in the parent composer, or choose **Start a new side chat**
from the composer's add tray. Selecting assistant text also offers **Ask in side
chat** unless the composer is read-only. Viewers and editors of a shared session
see none of these. In a read-only sub-agent session (a Claude Code sub-agent, or
a closed sub-agent other than a Codex side chat), the owner gets no
**Workspace → + → Side chat** either; the tabbed workspace sidebar
(`workspace_sidebar_v2`) doesn't apply this yet. Hovering an assistant response in the parent also offers **Side
chat from here**, which starts a side chat whose copied history ends at that
response. The parent then shows **1 side chat** (or **N side chats**, which opens a
menu) under the response a side chat branched from; clicking opens its tab, also
after a reload. Neither appears inside a side chat, while a response streams, or for
Codex native sessions. On mobile,
side chats open in a drawer; the header's **Conversation actions → Side
chats** reopens it. With `workspace_sidebar_v2` on, in a desktop app or desktop browser (not a touch client), side chats open as
tabs in the workspace sidebar, and **Side chats** shows the session's side chat
tab, or a New tab to start one. A generic hosted parent can start a new side chat
after stopping; this relaunches the parent and both use one runner. Sending to
an existing side chat or choosing Resume after the parent's runner exited (for
example, on its idle timeout) also relaunches the parent, then moves the side
chat to that runner. Close a side
chat with its tab's close button or its tab menu's Close; the parent and sibling
chats keep running. Close other tabs and Close all tabs, in the tab menu or the
rail's panel picker (⌄), stop every side chat they close, while sub-agent tabs
they close are only hidden.
Rename a side chat by double-clicking its tab or choosing **Rename** in its tab
menu in the Workspace rail. In the mobile drawer, double-tap a tab or use the
selected tab's Rename button. Enter or clicking away saves; Escape cancels. Enter
and Escape return focus to the tab. Rename is offered once the account is known.
The tabs sidebar (`workspace_sidebar_v2`) keeps numbered labels.
On another device, open the same parent: saved side chats appear in the existing
Workspace tab strip or mobile Side chats drawer. Discovery fetches up to 20 chats
without changing the active panel or tab. Tabs closed on this device stay closed
after reload; other devices keep their tabs. Side chats created before server
discovery was added remain local to their original browser.
In the Electron desktop app, Cmd/Ctrl+W also closes the selected side-chat tab
in a visible workspace rail. With no closable visible tab it returns to the
new-session page; Cmd/Ctrl+Shift+W closes the window. Grid workspaces are
excluded from tab dispatch and retain the window-close behavior.
With Settings → General → **Open sub-agents in the Workspace panel** on, a
plain click on a sub-agent (transcript link, composer indicator, Agents row or
graph node) opens it as a tab in the same strip, marked with a bot icon, and
reveals the panel; ancestors still open full screen. The tab's **Open full
screen** link opens the sub-agent's own page. Claude Code sub-agents and closed
sub-agents other than Codex side chats are read-only there too. Closing a
sub-agent tab only hides it; the sub-agent keeps running. Covered by
`tests/e2e_ui/agents/test_subagent_side_panel.py`.
In the desktop app, Settings → General → Desktop app → **Widen window when
opening the right sidebar** (off by default) widens the window by the sidebar's
width when the session's Workspace panel opens, so the chat keeps its width, and
shrinks it back on close. It moves left or caps at the screen edge, leaves
maximized and full-screen windows alone (closing there shrinks once restored),
and does not apply to the grid's shared panel. Covered by
`web/electron/e2e/desktop_right_sidebar_widens_window.e2e.js`.
While a side chat's own turn runs, typing a follow-up turns Interrupt into Send,
which queues or steers it as the main composer does; Escape still interrupts.
After that turn ends with only sub-agents or workers it started still running, a
generic side chat keeps its working indicator but shows Send, and Escape does not
interrupt, including after a reload; a native Codex side chat still shows
Interrupt. Its queue strip offers edit, steer, reorder and delete. Mod+Enter steers them all, or
queues the draft when Always steer is on.
Closing the side chat discards the follow-ups queued on that device. Other
devices keep their tabs and queued work. Closing still stops the chat's running
turn, as before. A closed Codex side chat resumes on its next message or Resume,
restoring its saved context if its native thread is gone. Below edit access, and
in a read-only sub-agent session, a side-chat tab (including one restored after a
reload or from another device) opens read-only, so it can't send or resume; the
tabbed workspace sidebar (`workspace_sidebar_v2`) doesn't apply this yet.
Editors keep the behavior above. A chat-only
side chat can also send messages from its direct URL without choosing a
workspace. The side-chat composer opens the same `/` menu
affordance as the main composer but with a narrower set — `/help` and the
session's skills: `/help` is answered locally and a recognised skill runs
in-process through `slash_command`; a native terminal side chat shows no menu
and forwards slash text to the vendor TUI.

**Side-chat settings:** for harnesses other than native Codex, open an unsent
side chat from the Workspace menu,
composer add tray, or Ask in side chat. Before sending, open the model pill
beside the microphone, open its configuration row, and select a model or effort.
Switch tabs and return to confirm the draft keeps the choice. Send the first
question and check it uses that selection. Change it again before a follow-up;
the parent's selection should stay unchanged. Repeat in the mobile drawer.
Changing only the model preserves unspecified effort and compatible explicit effort;
an incompatible explicit effort is cleared. Sending waits until a settings save
finishes, including after reopening the pane. A failed save preserves the message
draft and allows retrying the settings or sending with the previous selection.
If the native session's model list is empty, the picker uses the same host
catalog as the main composer until the session's list arrives.
Available choices follow the harness's capabilities; viewers and closed chats
cannot change them. A failed start keeps the draft and selections for retry
without changing the parent's settings. Native Codex shows these controls only
once the side-chat child exists, when both server and runner support them.
The first message uses the existing native fork flow and inherited settings;
later model and effort changes apply to the child's next turn. Native Codex
requires a concrete model selection; model-reset aliases are rejected without
saving changes. Effort can still be reset to the selected model's default.

**Side-chat quotes:** select text in the parent conversation and choose **Ask in
side chat**. It appends a removable quote to the visible side-chat tab, including
an unsent tab, while keeping the draft. With no eligible tab visible, it opens a
new unsent tab. In the desktop side-chat pane or mobile drawer, select transcript
text and choose **Reply** to quote it in that chat's composer. Adding a quote
keeps existing comments before that quote. Edit between quotes or after the last
one, then send when ready. Paste an image into any reply text field after the
side chat has started. The first question is text-only; an image paste there
explains that the chat must be started first. Codex side chats take text only: they
refuse attached files, and the server refuses them too. Grid sessions use the same reply
composer and support interleaved comments and pasted images too. A viewer whose
composer is read-only (for example a Read grant) gets neither **Reply** nor
**Ask in side chat** when selecting parent text.

**Desktop browser:** choose **+ → Browser** in the Workspace panel or press
⌘/Ctrl+T. Agent browser requests and chat links with in-app opening enabled
create or select a closable Browser soft tab automatically.

**Main session:** with `OMNIGENT_FEATURES=main_session` on the server, click the
sidebar's logo. Before there is a Main session it opens setup; after, the Main
session. `web/src/pages/MainSessionPage.test.tsx` and
`tests/server/routes/test_main_session_routes.py` cover the page and the routes.

**Desktop recent sessions:** hold Control and press Tab to open the five most
recent sessions. Continue pressing Tab (or Shift+Tab) to cycle, release Control
to switch, or press Escape to cancel.

## Driving it with the repro environment

Preconditions: a running instance (`verify-env start`, then `verify-env
doctor`), the built web UI, and at least one session (the `seeded_session`
fixture creates one). Run each test through the instance:

```sh
verify-env run -- python -m pytest <test> --ui-skip-build --video=on \
  --output="$VERIFY_EVIDENCE/sessions"
```

Tests that stop a runner, restart the server, or read the database cannot run
through `verify-env run`. They are marked "own environment" below; run them with
plain `uv run pytest`, which starts a private server for the test.

For the Factory board's gates, draft retention, ticket creation/search/detail and
linked-session navigation, the focused non-browser contract is
`pnpm --dir web exec vitest run src/projectHome/FactoryTicketBoard.test.tsx src/projectHome/FactorySmokeJourneys.test.tsx`.
This command needs no running server. The board requires runtime
`factory_available` and an opted-in project. UI-only
feature overrides cannot enable unavailable ticket routes.

- `pnpm --dir web exec vitest run src/shell/ChatHeader.test.tsx`
  covers desktop/phone links, href and board navigation. Manually, open a
  Factory project's Lead chat and follow **View board**.

- **`factory-project-automations` (component contract):**
  `pnpm --dir web exec vitest run src/projectHome/FactoryProjectAutomations.test.tsx src/projectHome/FactoryTicketBoard.test.tsx`
  covers the project filter, own and shared rows, the ⋯ menu actions, the Paused pill
  and ⚠, whole-card navigation, every shared page, the owner's New automation, the
  rail and phone-menu gate, and the absence of cost. It needs no server or browser.
  Manual check, with a server that reports `scheduled_task_projects` and automations
  on: open a Factory project, choose the rail's **Automations** tab, and expect the
  project's rows as cards. Open a row's ⋯ menu on your own row to run it, and expect
  "Run triggered". A shared row reads **Shared by** and has no ⋯ menu.

- **`session-grid` (browser contract):**
  `tests/browser_ui/chat/test_session_grid.py` drives sidebar drops, previews,
  the four-pane limit, independent sends, rejected-send recovery and live updates, reloads, pane closure,
  per-cell terminal input, switching without reattaching, active-cell shortcuts,
  keyboard cell cycling and workspace toggling,
  keyboard menu creation, inline rename/cancel/persistence, active-cell selection,
  shared workspace contents and width persistence, grid-wide maximize, rejected
  drops without navigation, sidebar
  reopening/deletion, highlighting all grid members, titlebar rearrangement and cancellation,
  mobile and tablet entry-point gating (including resize and reload), identity recovery, and missing/disabled grid routes. With the flag absent or false,
  ordinary session routes retain native link dragging and expose no grid menus,
  drop targets, or saved-grid sidebar entries. Run with `--browser-ui-skip-build --video=on` after building.
  Layout combinations and malformed local storage have unit coverage in
  `web/src/grid/gridLayout.test.ts`. For a real-server drive, the
  isolated server enables `grid_sessions_display_ui` by default. Also check a collapsed sidebar manually.
  Per-view render recovery, preserved neighboring drafts, usable cell controls
  and independent chat/terminal retry have component coverage in
  `web/src/grid/GridSessionPane.test.tsx`. To check manually, inject a render
  exception into one chat or terminal, confirm the other views stay usable,
  clear the fault, and choose **Try again** in the failed view.

- **`pin`:**
  `tests/e2e_ui/sessions/test_sidebar_pin_unpin.py::test_unpin_moves_session_back_to_recent`
- **`pin-undo`, sidebar row:**
  `tests/e2e_ui/sessions/test_sidebar_pin_unpin.py::test_undo_unpin_restores_pinned_slot`.
  The row menu (mobile) and header menu Unpin have web unit coverage only:
  unpin a pinned session, click Undo on the toast, and expect it back in the
  same Pinned position.
- **`pin-reorder`:**
  `tests/e2e_ui/sessions/test_sidebar_pin_unpin.py::test_drag_reorders_pinned_sessions`
  also pins an unpinned row by releasing it just below the last pin. Dropping
  an unpinned row onto either half of a pinned row has web unit coverage only.
- **`custom-order`:**
  `tests/browser_ui/test_sessions_appearance.py::test_custom_order_keeps_the_list_and_commits_on_drop`
  (built SPA, mocked backend) covers the menu, the insertion line,
  committing on drop, reload, new sessions above, per-tab state and the flag-off
  fallback.
  `tests/e2e_ui/sessions/test_sidebar_projects.py::test_move_session_into_new_project`
  files a session dropped on another project's row and releases a row over
  itself without navigating. Group limits, both Move menus and the click after a
  drag have web unit coverage in `web/src/shell/Sidebar.pinReorder.test.tsx`. No
  test drives a touch drag: in a narrow window open the drawer, press and hold a
  row, drop it on another row of its list, and expect the new order without the
  session opening. A fork's slot below its source has web unit coverage only:
  `web/src/shell/sidebarNav.test.ts` (lists, groups and nests) and
  `web/src/shell/Sidebar.test.tsx` (a Custom-order folder, including a fork
  listed before its source is remembered and one listed with a cutoff-second
  session, and Updated left unchanged).
- **`title-instructions`:**
  `tests/e2e_ui/sessions/test_session_title_instructions_setting.py` saves and
  clears the field in the browser, then checks the next Claude SDK session's
  title request against a scripted mock model. The field appears only when
  `/v1/info` reports `session_title_instructions`. Per-user isolation, limits
  and invalid stored values are covered in `tests/stores/test_user_settings_store.py`
  and `tests/server/routes/test_user_settings_routes.py`.
- **`touch-gestures`:**
  `tests/e2e_ui/sessions/test_touch_input_gestures.py::test_session_row_swipe_tracks_finger`,
  `tests/e2e_ui/sessions/test_touch_input_gestures.py::test_session_row_left_swipe_opens_default_delete_confirmation`,
  `tests/e2e_ui/sessions/test_touch_input_gestures.py::test_session_row_long_press_opens_actions_menu`,
  `tests/e2e_ui/sessions/test_touch_input_gestures.py::test_row_actions_use_long_press_on_unfolded_foldable`,
  `tests/e2e_ui/mobile/test_session_row_touch_gestures.py::test_session_row_long_press_with_wobble_opens_menu`,
  `tests/e2e_ui/sessions/test_sidebar_touch_divider_and_row_controls.py::test_sidebar_divider_touch_drag_resizes`,
  `tests/e2e_ui/sessions/test_inline_panel_resize.py::test_touch_resize_keeps_drag_range_on_narrow_desktop_width`.
  Swipe-action defaults and the Touch & mobile settings have web unit coverage only.
- **`rename`:**
  `tests/e2e_ui/sessions/test_sidebar_rename.py::test_rename_session_enforces_user_title_limit`,
  `tests/e2e_ui/sessions/test_header_session_menu.py::test_header_session_menu_renames_owner_and_hides_for_subagent`.
  The desktop shortcut, including draft preservation, cancellation, and reload:
  `tests/e2e_ui/sessions/test_sidebar_rename.py::test_rename_hotkey_edits_sidebar_rows_in_sequence`,
  `tests/e2e_ui/sessions/test_header_session_menu.py::test_rename_hotkey_from_composer_persists_and_cancels`.
  The iOS drawer rename under the soft keyboard:
  `tests/e2e_ui/mobile/test_rename_keeps_sidebar_sessions_reachable.py::test_rename_keeps_sidebar_sessions_reachable`,
  `tests/e2e_ui/mobile/test_rename_keeps_sidebar_sessions_reachable.py::test_rename_scrolls_edit_row_into_view_above_keyboard`
- **`mobile-drawer-swipe`:**
  `tests/browser_ui/chat/test_mobile_sidebar_swipe_to_close.py::test_swipe_left_closes_open_drawer`,
  `tests/browser_ui/chat/test_mobile_sidebar_swipe_to_close.py::test_drawer_stays_open_for_scroll_and_short_drag`.
  These touch-drive the built SPA in desktop Chromium at a phone viewport with
  mocked APIs and a stubbed iOS bridge. Thresholds, multi-touch and long-press
  hand-off are covered in `web/src/hooks/useSidebarSwipeToClose.test.tsx`.
  In landscape and other wide mobile viewports, the same gestures resize the
  docked sidebar under the finger before settling it open or closed, and a close
  swipe may begin within 24px on the content side of its divider. Component
  coverage lives in `web/src/shell/Sidebar.mobileDrawer.test.tsx`.
- **`archive`:**
  `tests/e2e_ui/sessions/test_sidebar_bulk_actions.py::test_bulk_archive_moves_session_to_archived`,
  `tests/e2e_ui/sessions/test_archived_project_filter.py::test_archived_project_filter_narrows_and_resets`,
  `tests/e2e_ui/sessions/test_archived_project_filter.py::test_archived_project_filter_load_more_pages_through`
- **`archive`, running-session prompt:** component coverage in
  `web/src/shell/Sidebar.archive.test.tsx` (quick button, row menu, bulk
  selection, chaining into the worktree prompt) and
  `web/src/shell/HeaderConversationMenu.test.tsx` (header menu and desktop
  Session → Archive); `web/src/shell/AppShell.test.tsx` covers a session opened
  outside the loaded sidebar pages. Manually: send a message that keeps the agent busy, hover
  its row, click Archive, and expect the dialog; Cancel leaves the row.
- **`row-quick-actions`:** `web/src/shell/Sidebar.rowActions.test.tsx` covers the
  narrow panel, keyboard actions, width boundary, skim, menu and dialog holds,
  and touch/mobile exclusions (an editing row renders the editor as before).
  `web/src/shell/Sidebar.archive.test.tsx`
  covers archive flows; `tests/e2e_ui/sessions/test_sidebar_row_layout.py`
  checks the flush panel edge and expansion. `web/src/pages/SettingsPage.test.tsx`
  covers Reset to defaults; export and import are in
  `web/src/lib/settingsPortability.test.ts`. Manually: resize below and above
  320px, hover a row and move onto its actions. Turn the setting off; only the
  "…" action remains and its menu lists Pin and Archive.
- **`archive`, worktree prompt:**
  `tests/server/integration/test_sessions_archive.py::test_archive_stop_removes_worktree_when_requested`
  and
  `tests/server/integration/test_sessions_archive.py::test_delete_worktree_requires_archive`
  (plain `uv run pytest`) cover the opt-in teardown that keeps the branch and
  the rejected request without archive. The prompt, remembered choice, and the
  archive-only fallback on a server without cleanup have component coverage in
  `web/src/shell/Sidebar.archive.test.tsx` and
  `web/src/shell/HeaderConversationMenu.test.tsx`. Manually: archive a
  worktree session from the row menu, bulk selection, and header menu, and
  expect the dialog each time; an idle session without a worktree archives
  silently.
- **`palette-ui-feature-overrides`:** component coverage in
  `web/src/shell/FeatureFlagsPicker.test.tsx`, `web/src/shell/CommandPalette.test.tsx`,
  and `web/src/shell/ChatHeader.test.tsx`; storage and server gating are covered
  in `web/src/lib/uiFeatureOverrides.test.ts` and `tests/server/test_ui_feature_overrides.py`.
  **Terminal theme colors**, on and off:
  `tests/e2e_ui/sessions/test_terminal_theme.py` (`test_terminal_follows_a_custom_theme_and_changes_with_it`,
  `test_terminal_keeps_its_fixed_colors_with_terminal_theme_colors_off`), with unit coverage in
  `web/src/components/theme/useTerminalIsDark.test.ts` and `web/src/lib/terminalPalette.test.ts`.
  Manually: enable the preview from the old palette, choose an override in
  QuickPick, then use the amber header flag to restore Automatic. Each changed
  choice reloads; selecting the current choice returns without reloading.
- **`palette-session-commands`:**
  `tests/e2e_ui/sessions/test_quick_pick_palette.py::test_quick_pick_on_an_open_session`
  runs with `quick_pick_palette` on: Rename session from ⌘K opens its dialog
  with focus in the name field, and Go to Session… moves focus to the switcher
  and back on Escape. Each action's gates and handlers have unit coverage in
  `web/src/shell/HeaderConversationMenu.test.tsx` and
  `web/src/shell/openSessionCommands.test.ts`.
- **`unarchive`, header menu:**
  `tests/e2e_ui/sessions/test_archived_session_header_menu.py::test_archived_session_header_menu_offers_unarchive`.
- **`unarchive`, open archived session's sidebar row:**
  `tests/e2e_ui/sessions/test_open_session_sidebar_reveal.py::test_archived_session_opened_from_search_shows_unarchive_in_sidebar`
  opens an archived session from ⌘K and unarchives it from its revealed row.
  Placement, shared sessions, older live sessions and the display cap are
  covered in `web/src/shell/Sidebar.openSession.test.tsx`. Direct link,
  manually: archive one of your sessions, paste its `/c/<id>` URL into a new
  tab, and expect its row in the sidebar with Unarchive on hover.
- **`archive`, Archived view search, and `unarchive` from its row:**
  `tests/e2e_ui/sessions/test_archived_search.py::test_search_finds_an_archived_session_and_unarchives_it`
  searches Settings › Archived (no match, clear, combined with a project), then
  unarchives a match and lands in the restored session.
- **`unarchive`, Archived view bulk selection:** web unit coverage only.
  Manually: archive two sessions, open the archived view, choose Select, pick
  both, and choose Unarchive; expect both back in the main list.
- **`unarchive`, Undo toast:**
  `tests/e2e_ui/sessions/test_sidebar_lifecycle.py::test_sidebar_session_organization_round_trip`
  archives two sessions and restores both to Mine through Undo, including after
  a reload. The pill's × and its 5-second close while hovered have web unit
  coverage in `web/src/shell/archiveUndoToast.test.tsx`.
- **`delete`:**
  `tests/e2e_ui/sessions/test_sidebar_delete.py::test_delete_session_removes_row_and_from_store`,
  `tests/e2e_ui/sessions/test_sidebar_bulk_actions.py::test_bulk_delete_removes_sessions`
- **`export`, header menu (own environment):**
  `tests/e2e_ui/sessions/test_export_chat_menu.py::test_header_session_menu_offers_export`,
  `tests/e2e_ui/sessions/test_export_chat_menu.py::test_header_export_downloads_transcript`
  seed the transcript into the spawned server's database; run them with plain
  `uv run pytest`, outside `verify-env run`.
- **`unread`, sidebar row menu:**
  `tests/e2e_ui/sessions/test_sidebar_mark_unread.py::test_mark_unread_lights_the_dot_and_persists_across_reload`,
  `tests/e2e_ui/sessions/test_sidebar_mark_unread.py::test_unread_dot_survives_reload_from_localStorage_when_server_seed_is_empty`.
  Cross-client sync:
  `tests/e2e_ui/sessions/test_sidebar_mark_unread.py::test_reading_on_one_client_clears_the_dot_on_another_open_client`,
  `tests/e2e_ui/sessions/test_sidebar_mark_unread.py::test_marking_unread_on_one_client_lights_the_dot_on_another_open_client`.
  The header-menu rename test above lists Mark as unread; manually choose it
  and expect the row's dot. The row dropdown's Mark as read action has coverage
  in `web/src/shell/Sidebar.readStateActions.test.tsx`. Right-click read-state
  actions need a manual check: mark an idle row unread, expect its dot, then
  choose Mark as read and expect it cleared.
- **`background-work-notifications`:**
  `tests/e2e_ui/sessions/test_background_work_notifications.py::test_turn_end_waits_for_background_work`
  posts `external_background_work` reports for the session, the way a native
  runner does. The setting's persistence is in `web/src/pages/SettingsPage.test.tsx`;
  release, drop and prompt cases are in `web/src/hooks/useIdleNotifications.test.tsx`.
- **`unread`, bulk selection:** coverage in
  `web/src/shell/Sidebar.readStateActions.test.tsx`, without a browser test. Select
  idle sessions with at least one unread row, choose Mark as read, and expect
  their dots to clear and selection mode to close. Select only read sessions,
  choose Mark as unread, and expect their dots to appear and selection to close.
- **`project`, sidebar row and header folder tag:**
  `tests/e2e_ui/sessions/test_move_to_project.py::test_move_session_into_project_regroups_sidebar_row`
  and, seeding its own environment,
  `tests/e2e_ui/sessions/test_header_move_to_project.py::test_header_folder_tag_moves_session_into_existing_project`.
  Repeat from the header menu's Add to project by hand and expect the row to
  regroup under that project.
- **`siblings`, moving existing sessions:** use an owned active session and nest.
  Drag into the nest, then onto **Remove from nest** in the footer. Repeat through
  the sidebar kebab and right-click **Move session → Nests**, search by a nest or
  member title, and reload to confirm membership. **Projects** retains its own search.
- **`siblings`, collapsed project folder:** component coverage at phone and
  desktop widths in `web/src/shell/Sidebar.heldFamily.test.tsx`. Open a nested
  session's parent while its project folder is collapsed and expect its nested
  rows under the folder header, on a phone and on desktop.
- **Right-click menu:**
  `tests/e2e_ui/sessions/test_sidebar_context_menu.py::test_right_click_opens_session_actions_menu`
- **`project-rename`, project header right-click and three-dot menus:**
  `tests/e2e_ui/sessions/test_project_rename_dialog_focus.py::test_rename_dialog_preselects_name_so_typing_replaces`
  covers typing across the menu's exit animation from both menus.
- **`project-rename`, double-click the folder name:**
  `tests/e2e_ui/sessions/test_project_inline_rename.py` saves with Enter and
  checks the server, cancels with Escape, and shows a duplicate name's toast.
- **`fork`, message cutoff:**
  `tests/e2e_ui/fork_session/test_fork_from_middle.py::test_fork_from_middle_truncates_history`,
  plus agent switching (own environment):
  `tests/e2e_ui/fork_session/test_fork_switch_agent.py::test_fork_switch_agent_carries_history`.
  Its SDK-to-SDK target is a built-in agent that only the test's own server
  loads; run it with plain `uv run pytest` so that target is available.
- **`fork`, models on a new sandbox:**
  `tests/e2e_ui/fork_session/test_fork_sandbox_gateway_models.py::test_fork_onto_new_sandbox_lists_its_gateway_models`
  forks a hostless Claude Code session from a message onto a new sandbox whose
  gateway lists the models, keeping Claude Code and switching to Codex. The
  server and its model discovery are real; nothing is provisioned.
- **`fork`, sidebar row while the session list lags:**
  `tests/e2e_ui/fork_session/test_fork_appears_in_sidebar.py::test_fork_row_while_list_lags_and_push_misses_fork`
  hides the fork from list reads and pushes; the row must appear after Clone and
  stay after the user returns to the source session.
- **`fork-sandbox-repositories`, header, message, sidebar row, right-click, and phone header:**
  `tests/browser_ui/chat/test_fork_sandbox_repositories.py::test_sandbox_fork_edits_multiple_repositories_and_branches`
  runs without a repro instance using `uv run pytest <test>
--browser-ui-skip-build --video=on --output=<evidence-directory>`.
  Each entry checks current-branch prefilling and the unpushed-branch fallback.
  Each also selects **Same sandbox**, checks directory reuse and exclusion of
  unrelated sandboxes, then switches back to a fresh sandbox.
  Desktop and phone header variants remove a repo, search for another, choose
  independent branches, and check the fork request and navigation. The message
  variant submits the inherited selection and checks the history cutoff; sidebar
  variants stop after opening and checking the prefill. The built SPA uses mocked
  sandbox and GitHub responses and advertises support for editable fork workspaces;
  this proves browser behavior and the submitted payload, not sandbox provisioning.
- **`workspace-recovery`, desktop and mobile conversation, Canvas, and side-chat cards:**
  `tests/browser_ui/chat/test_workspace_missing_recovery.py::test_continue_missing_workspace_in_another_directory`
  runs without a repro instance using `uv run pytest <test>
--browser-ui-skip-build --video=on --output=<evidence-directory>`.
  The browser contract covers the error action, visible explanation, blank
  destination, rejected missing directory, directory browser, preflight before
  fork and launch, and navigation to copied history while the original remains
  available. The new session renders the source's workspace failure as a
  historical notice without another recovery action, including after reload.
  All three surfaces run at desktop and phone widths; the side-chat pane and
  mobile drawer recover the child while leaving the neighboring parent intact.
  Host filesystem and fork/launch responses are mocked; this does not prove a
  native CLI received history or started in that directory.
- **`compaction-model-recovery`:**
  `tests/harnesses/codex_native/forwarder/test_turn_errors.py::test_error_during_compaction_reports_the_previous_model_it_ran_on`
  covers detection;
  `tests/server/integration/test_sessions_endpoints.py::test_native_failures_are_coded_live_and_after_reload`
  (plain `uv run pytest`) covers the card live and after reload, including
  retryable and expired-login failures that keep their own codes;
  `tests/runner/test_codex_model_pick_fallback.py::test_fork_onto_another_model_rebuilds_history_instead_of_cloning`
  covers the rebuilt fork, and
  `tests/runner/test_codex_model_pick_fallback.py::test_fork_onto_another_model_fails_when_its_history_cannot_be_rebuilt`
  its failed rebuild. The card's hint and **Fork session…** action have
  component coverage in `web/src/components/blocks/StatusBlocks.test.tsx`.
  No browser test drives the card into the fork dialog.
- **`fork`, whole session and resources:**
  `tests/e2e_ui/fork_session/test_fork_preserves_image_attachment.py::test_fork_carries_image_reference_and_its_resource`.
  This uses the header menu and checks that the fork's image URL loads.
  The dialog's permission-mode picker for native targets has component
  coverage in `web/src/shell/ForkSessionDialog.test.tsx`; drive the model and
  effort pickers by hand: fork a Codex session, pick another effort, and expect
  the new session's pill to show it.
  Duration coverage:
  `tests/e2e_ui/fork_session/test_fork_retains_worked_for.py::test_fork_retains_worked_for_duration`,
  and transcript-copy integration coverage (plain `uv run pytest`):
  `tests/server/integration/test_sessions_fork.py::test_fork_copies_transcript_content_with_fresh_ids`
- **`fork-custom-agent`, message action:**
  `tests/e2e_ui/fork_session/test_fork_session_scoped_custom_agent.py::test_fork_switches_onto_session_scoped_custom_agent`
  creates a custom-agent session, selects it as the target, and checks the
  copied transcript and bound agent. The header/custom-agent combination needs
  a manual drive: choose that target from the header's Fork dialog and check
  that the full transcript and chosen agent survive in the new session. Record
  the selection, navigation to a different session, transcript readback, and
  the target agent returned by the session API. Repeat from a message with a
  later turn present to distinguish message cutoff from the whole-session fork.
- **`fork-access` (server integration, plain `uv run pytest`):**
  `tests/server/integration/test_sessions_permissions.py::test_fork_session_requires_read_access`,
  `tests/server/integration/test_sessions_permissions.py::test_fork_switch_binds_session_scoped_target_with_access`,
  `tests/server/integration/test_sessions_permissions.py::test_fork_switch_denies_session_scoped_target_without_access`.
  These exercise authenticated routes and stores; the single-user browser
  recipe cannot prove cross-user access rules.
- **`fork`, model row for a native target:**
  `web/src/shell/ForkSessionDialog.test.tsx` ("Cursor target") covers the
  host-resolved Cursor model row next to the mode: an explicit pick is sent as
  the fork's model override; a failed lookup with only the mode touched sends
  no model.
- **`clone`:**
  `tests/e2e_ui/sessions/test_clone_session.py::test_clone_session_copies_transcript_and_navigates`,
  `tests/e2e_ui/fork_session/test_typed_workspace_enables_clone.py::test_typed_tilde_workspace_enables_clone`
  Closing mid-clone has component coverage in `web/src/shell/ForkSessionDialog.test.tsx`
  (`clone outliving its form`). To drive it by hand, delay `POST …/fork` in the
  browser, close the dialog after Clone, and expect a toast whose **Open** opens the clone.
- **`unsupported-sandbox-actions`:**
  `tests/e2e_ui/fork_session/test_sandbox_disabled_controls.py::test_sandbox_fork_enabled_and_switch_host_disabled`
  checks that the header, sidebar context menu, and message action offer Fork, and
  that the composer host menu's Switch host stays disabled, at desktop and phone
  widths. It checks hover, keyboard focus, and ignored activation for Switch host.
  The Arclet session forks to connected hosts and a new Arclet:
  `tests/e2e_ui/fork_session/test_sandbox_disabled_controls.py::test_arclet_session_forks_onto_connected_hosts_and_a_new_arclet`.
  The server and transcript are real; Databricks Sandbox and Arclet metadata is
  patched at the browser boundary, and no live sandbox is provisioned. Direct form
  and reconnect guards have component coverage in `web/src/shell/ForkSessionDialog.test.tsx`,
  `web/src/shell/SwitchHostDialog.test.tsx`, and
  `web/src/shell/ReconnectSessionDialog.test.tsx`. Header fallbacks, including
  mobile, are covered by `web/src/shell/ChatHeader.test.tsx`.
  Failed lookups, recovery, hostless sessions, and shared sessions with unlisted
  hosts are covered by `web/src/hooks/useSessionActionRestrictions.test.tsx`.
  Host-menu loading/error explanations and the default status badge's disabled
  action have component coverage in `web/src/components/HostBadge.test.tsx`.
  Loading-to-enabled keyboard focus is covered there and in
  `web/src/components/DisabledActionTooltip.test.tsx`. The fork and switch-host
  dialog suites also cover loading-to-form focus; the tooltip suite checks that a
  cleared explanation does not reopen without interaction.
  Supported host-switch UI coverage:
  `tests/e2e_ui/sessions/test_host_badge.py::test_host_badge_switches_the_session_to_another_host`
  checks the release/launch requests with stubbed host APIs.
- **`switch-host-sandbox` (server integration, plain `uv run pytest`):**
  `tests/server/integration/test_host_session_binding.py::test_session_moves_from_its_host_onto_a_new_managed_sandbox`
  moves a session from a connected host onto a fake-launched sandbox host that
  registers over the real tunnel;
  `test_message_sent_while_a_moved_session_provisions_waits_for_the_sandbox`,
  `test_concurrent_sandbox_moves_launch_one_sandbox`,
  `test_runner_bound_during_a_sandbox_move_keeps_the_session`,
  `test_refused_sandbox_move_restores_the_session_binding`,
  `test_sandbox_move_failing_partway_restores_the_session_binding`, and
  `test_sandbox_move_refuses_without_touching_the_session` in the same file cover
  the held message, racing moves and runner binds, refused or interrupted moves,
  and the guards;
  `tests/server/integration/test_sessions_permissions.py::test_move_to_managed_sandbox_requires_owner_access`
  covers the owner-only gate. The dialog's sandbox rows (hidden on servers without
  `move_to_managed_sandbox`), repository validation, and refused-launch
  recovery have component coverage in `web/src/shell/SwitchHostDialog.test.tsx`;
  routing the move by the new sandbox's host id is covered in
  `web/src/lib/identity.test.ts`. No browser test drives the dialog into a live
  sandbox launch.
- **`reconnect`, spinner (own environment):**
  `tests/e2e_ui/chat/test_reconnecting_spinner.py::test_reconnecting_state_shows_spinner`
  seeds an error item directly into the spawned server's database.
- **`reconnect`, offline-host cause (own environment):**
  `tests/e2e_ui/sessions/test_session_host_offline.py::test_offline_native_host_refuses_input_and_keeps_reconnect_action`
  creates Claude/Codex native-wrapper sessions on a real disposable host, stops
  the host and its runners, and checks that both client retry contracts refuse
  without transcript input, failed status, or pending work. It covers missing
  and stale runner bindings, reload, the host menu's Reconnect action, and a
  refused retry with no extra items. Repeat with `--device='iPhone 13'` for
  the mobile entry point; keep browser evidence outside the checkout.
- **`reconnect`, stopped session (own environment):**
  `tests/e2e_ui/sessions/test_sidebar_stop.py::test_stopped_session_shows_reconnect_affordance`
- **`reconnect`, completed turn after host handoff (own environment):**
  `tests/e2e/test_runner_exit_replica_handoff_e2e.py::test_host_report_after_handoff_preserves_only_completed_turns`
  moves a real host tunnel to a different server replica while its runner
  stays on the original replica, then kills that owned runner. Reloaded API
  snapshots keep completed work idle; interrupted work and runners that never
  connected still fail. The OpenAI Agents harness uses local scripted replies.
- **`reconnect`, idle replica handoff (own environment):**
  `tests/e2e_ui/sessions/test_idle_runner_handoff.py::test_idle_session_stays_healthy_after_unreadable_replica_handoff`
  moves a real runner between two servers sharing storage, then makes the old
  server's session and liveness reads unavailable through its production grace
  period. A completed legacy transcript without saved lifecycle state must
  remain readable without a disconnect error, including when the browser
  returns to the old server after its reads recover.
- **`reconnect`, completed Claude Task child (own environment):**
  `tests/e2e_ui/sessions/test_claude_native_idle_handoff.py::test_completed_claude_child_survives_stale_status_handoff`
  drives a real Claude-native parent and its Agent tool through child completion,
  then stages stale saved `running` state and moves the runner to a fresh server.
  After a real tunnel loss and the production disconnect grace, the child's
  result stays readable without a chat error or failed Agents-row status,
  including after reload. Only model replies and stale persistence are staged.
  Requires Claude Code and tmux; machine-managed Claude credentials need an
  isolated container for the local model endpoint.
- **`stop`, `archive`, active sub-agents (own environment):**
  `tests/e2e/test_parent_stop_subagents_e2e.py::test_native_parent_teardown_preserves_child_outcome`
  drives real Claude and Codex parents, native children, a host daemon, and its
  dedicated runner through the public Stop/Archive APIs. Only model replies are
  scripted. It waits through the production disconnect grace and includes a
  real runner crash that must still report a failure. Requires both native
  CLIs and tmux; Claude's machine-managed credentials require an isolated
  container for the local model endpoint.
- **`stop`, `archive`, host-bound sub-agent children:**
  `tests/server/integration/test_session_host_launch.py` (`-k shared_runner`)
  creates a child through `POST /v1/sessions` with `host_id` and
  `parent_session_id`, so it rides its parent's runner over a real host tunnel.
  Archiving, stopping, or relaunching the child leaves that runner up for the
  parent and its siblings, including a grandchild still bound to the root's
  runner; a child bound to a runner of its own still tears it down.
- **`stop`, `side-chat-lifecycle`, hosted side chats (own environment):**
  `tests/e2e_ui/sessions/test_stop_side_chats.py::test_stop_session_stops_hosted_side_chats`
  drives the desktop row's actions menu and the mobile long-press menu with a
  real host. Side chats share their parent's runner. Closing one leaves its parent
  and sibling working; stopping the parent stops that shared runner and keeps
  all histories. An unrelated session stays online, and a new side chat
  relaunches its parent before both share the replacement runner.
  Only model replies are scripted.
- **`side-chat-lifecycle`, shared-runner recovery (server integration, plain `uv run pytest`):**
  `tests/server/integration/test_session_host_launch.py::test_side_chat_message_relaunches_exited_source_runner`,
  `tests/server/integration/test_session_host_launch.py::test_side_chat_retry_relaunches_exited_source_runner`,
  and
  `tests/server/integration/test_session_host_launch.py::test_side_chat_message_rebinds_to_already_relaunched_source_runner`
  use a mock host. After the parent's runner exits, a side-chat message or
  Resume relaunches the parent on its host and initializes the side chat on the
  replacement runner. A parent that already has a replacement is reused
  without another launch.
- **`side-chat-lifecycle`, shared-runner recovery (real host, plain `uv run pytest`):**
  `tests/e2e/test_host_e2e.py::test_host_side_chat_recovers_after_shared_runner_exits`
  kills the shared runner while the host stays connected. The side chat's next
  message relaunches the parent's runner and both continue on it; after a
  second kill, Resume on the side chat does the same. Only model replies are
  scripted.
- **`side-chat-lifecycle`, creation entry points:**
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py` covers `/side`, the Workspace
  menu, the composer add tray, selected text's Ask in side chat action, and the
  mobile side-chat drawer. Its stale-branch scenarios simulate a stopped parent
  runner and verify parent recovery before binding; the hosted lifecycle test
  above proves live-parent reuse with actual runner processes.
- **`side-chat-anchors`, Side chat from here and response links:**
  `tests/e2e_ui/chat/test_side_chat_from_response.py` branches from an earlier response,
  checks the model sees only history up to it, and reopens the side chat through its
  link after a reload; `test_side_chat_entrypoints.py::test_side_chat_sends_with_stale_branch_metadata`
  checks that `/side` and the Workspace menu leave no link under the last reply.
  `web/src/components/chat/sideChatAnchors.test.tsx` covers the action's gating, the
  singular and plural links and menu, and direct-open side chats.
  `tests/server/routes/test_sessions_fork.py` covers label stamping, truncation,
  rejected response ids, no anchor without a response on a real store, and owner-only listing.
- **`side-chat-settings`, desktop panel and mobile drawer:**
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py::test_side_chat_sends_with_stale_branch_metadata`
  checks that a legacy harness without advertised picker capabilities hides the
  control after slash and Workspace creation;
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py::test_side_chat_opens_in_a_drawer_on_mobile`
  checks the same gate in the mobile drawer.
  `tests/browser_ui/chat/test_model_catalog.py::test_side_chat_model_settings_before_and_after_first_message`
  checks the add tray and Workspace entry points on desktop and mobile with mocked
  session APIs, including fork-time draft settings and later child-only updates.
  `web/src/components/chat/SideChatSettings.test.tsx`
  covers explicit child targeting, compatible effort choices, rejected updates,
  harness capabilities, parent-runner reconnect recovery, and viewer/closed states.
  `tests/server/integration/test_sessions_child_sessions.py::test_codex_side_settings_are_saved_and_forwarded_only_to_child_turn`
  covers a parent whose live reported model differs from its saved web selection:
  an untouched child follow-up retains the live model. It also checks that model
  reset aliases fail without changing the saved model or effort.
- **`side-chat-rename`, desktop rail and mobile drawer:**
  `web/src/shell/WorkspacePanel.test.tsx` renames through rail double-click, the
  rail tab menu, the drawer's double-click handler and its Rename button, then
  checks focus after Enter, Escape and blur, per-account names, and editor
  cancellation on account changes. Delayed HTTP fork responses cover editors
  surviving child creation and deduplication onto named or unnamed tabs, including
  a background pending tab and cancellation after rekey. Untouched editors preserve
  existing or concurrently updated names on Enter or blur; edited drafts save to
  the real child. The drawer case dispatches a synthetic `dblclick`; it does not
  prove real touch delivery, so check a
  double-tap on a phone. `web/src/hooks/useSideChats.test.tsx` checks blank
  names, same-mount identity changes, an older client's store rewrite,
  pending-tab creation (including onto an already-open tab, named or not),
  another window clearing, closing or renaming tabs, and delayed creation across
  identity changes or navigation. Storage-failure cases cover both partial-write
  directions, fully failed writes, later destination closure and successful retry.
  A changed session-name snapshot, including a sibling rename, discards an unsaved
  rekey-name fallback; names in another parent session do not affect it. Selection
  alone does not rewrite the name store. `web/src/lib/sideChatNames.test.ts` checks
  the stored format. To see it in the
  app, start two side chats, rename one by double-click and the other from its
  tab menu, reload, and expect both names.
- **`side-chat-quotes`, desktop Ask in side chat and Reply:**
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py::test_ask_in_side_chat_opens_a_quoted_side_chat_tab`
  checks pending/live tab reuse, interleaved comments, pasted images, and replies
  sent only to the child. Hide Workspace and repeat Ask in side chat to verify
  a new tab opens instead of changing the hidden draft.
  `tests/e2e_ui/collaboration/test_sharing_journey.py::test_share_grant_downgrade_revoke_journey`
  checks that an Edit collaborator is offered Reply on selected text and a
  Read viewer is not.
- **`side-chat-quotes`, mobile drawer Reply:**
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py::test_side_chat_opens_in_a_drawer_on_mobile`
  checks that Reply stays on screen and interleaved comments with a pasted image
  reach only the side chat. Component coverage in `web/src/components/chat/SideChatPane.test.tsx`
  checks side-chat and grid composers, quote removal, preserved text/files, read-only chats, and starting-tab
  eligibility; `web/src/pages/ChatPage.composer.test.tsx` checks target routing
  and parent isolation. In an embedded app, repeat text selection in both the
  parent and side chat and check the popup's theme and button styling.
- **`side-chat-lifecycle`, another device:**
  `tests/e2e_ui/chat/test_side_chat_entrypoints.py::test_side_chat_follows_the_user_to_another_device`
  starts a side chat in the desktop rail, opens it from a phone-sized browser
  context with its own storage using the automatically restored tab, sends a follow-up,
  closes it there, and checks that only the phone tab stays closed after reload.
- **`side-chat-lifecycle`, direct chat-only URL (browser contract):**
  `tests/browser_ui/chat/test_side_chat_resume.py::test_runnerless_side_chat_sends_from_its_direct_url`
  opens a runnerless child directly and sends a message without a directory
  picker. Session metadata and message dispatch are mocked.
- **`side-chat-lifecycle`, `side-chat-settings`, native Codex:**
  `tests/e2e_ui/chat/test_native_codex_side_chat.py::test_native_codex_side_chat_inherits_context_and_closes_independently`
  drives a real Codex CLI and app-server with scripted model replies. It checks
  inherited context in the model request, discovery and a follow-up from an
  independent browser context, isolated follow-ups, and a parent
  that stays usable after closing its side chat. Desktop/mobile variants create
  a side chat through the Workspace menu or `/side`, then change its model and
  effort before a follow-up. Scripted provider requests verify the actual model
  switch, inherited context, effort reset and unchanged parent settings.
- **`reconnect`, desktop app (own environment):**
  `tests/e2e_ui/sessions/test_reconnect_local_host_from_app.py::test_desktop_reconnect_performs_local_host_reconnect`,
  `tests/e2e_ui/sessions/test_reconnect_local_host_from_app.py::test_desktop_reconnect_failure_offers_retry`,
  `tests/e2e_ui/sessions/test_reconnect_arca_from_app.py::test_desktop_reconnects_arca_from_current_chat`,
  `tests/e2e_ui/sessions/test_reconnect_arca_from_app.py::test_desktop_arca_reconnect_failure_offers_retry`,
  `tests/e2e_ui/sessions/test_reconnect_arca_from_app.py::test_desktop_send_reconnects_offline_arca_then_sends`
  drive the real SPA and server with an injected desktop bridge and offline host
  responses. The Arca journeys cover a remembered host and a host that was not
  saved; they check one-action start, progress, failure and retry,
  and a message that waits for the host, not live SSH or the desktop's consent
  console.
- **`reconnect`, asleep sandbox:**
  `tests/e2e_ui/sessions/test_host_asleep_composer.py::test_reconnect_host_wakes_asleep_sandbox_in_status_dot`
  drives the real SPA and server with the session patched to an asleep Arclet
  host. It checks that opening the session leaves the sandbox asleep (does not
  send `retry_session` on its own), and clicking Reconnect host sends
  `retry_session`, spins the chip and menu dots with no toast, and turns them
  green once `/health` reports the host online. Sibling tests cover a failed
  wake's error toast and Reconnect host retry, a session opened mid-wake, and a
  wake whose stage outlasts its limit. Recalling an old prompt with ↑ leaves
  it asleep and typing a prompt past five characters wakes it, in
  `test_typing_a_prompt_prewarms_asleep_sandbox` of the same file; the
  threshold, once-per-draft and browser-only command rules are in
  `web/src/hooks/useSandboxAutoWake.test.ts` and
  `web/src/pages/ChatPage.composer.test.tsx`. No passive open wake, Files/Changes/Pull
  Requests picks (including loading-time deferred picks and mobile menu
  drawers), and the one-wake-per-session sharing are covered by
  `web/src/hooks/useSandboxAutoWake.test.ts`,
  `web/src/hooks/useSessionReconnect.test.ts`,
  `web/src/shell/WorkspacePanel.test.tsx`, and
  `web/src/shell/AppShell.test.tsx`. None of them resume a live
  sandbox.
- **`host-recovery`, host request, store ordering, and runner initialization:**
  `tests/server/test_host_session_recovery.py`,
  `tests/server/integration/test_host_tunnel_route.py::test_host_requests_recovery_without_blocking_tunnel`,
  `tests/stores/test_conversation_store_split_db.py::test_recovery_state_shares_input_transaction_and_workspace_scope`,
  `tests/host/test_connect.py::test_recovery_launch_requires_restored_workspace`,
  `tests/runner/test_suppress_recovery_turn.py`.
  Run with plain `uv run pytest`. The UI marker is covered by
  `web/src/components/blocks/SystemMessage.test.tsx`.
  Live proof uses an ordinary host or provider host with restored files and the
  host opt-in enabled: restart it during an active task, then confirm completion
  in the same chat without another message. Completed and stopped sessions must
  receive neither a launch nor a continuation. Repeat with opt-in disabled.
  Keep native harness and provider lifecycle evidence separate from these tests.

- **`message-recovery`, native binding races (own environment):**
  `tests/e2e/test_native_runner_binding_races_e2e.py::test_native_send_rechecks_binding_after_runner_miss`
  drives real servers, runners, and Claude/Codex CLIs with a mock model. It
  covers first binding on a sibling replica and local runner replacement,
  including explicit retry on the owner and exactly-once prompt/reply checks.
- **`message-recovery`, native host crash (own environment, live model):**
  `tests/e2e/test_native_host_reconnect_e2e.py::test_native_message_survives_host_restart`
  uses a real server, host daemon, host-launched runners, and Codex CLI. After
  a successful tool-using turn it kills the daemon, sends one follow-up, and
  restarts the same host beyond the ten-second runner grace. The original
  input must complete its file write exactly once on a new runner, without
  resending or persisting a failed turn. Requires `codex`, `tmux`,
  `OMNIGENT_E2E_CODEX_NATIVE=1`, and live `--llm-api-key` credentials (optionally
  `--profile`). Logs and timing evidence remain in pytest's temporary directory.
- **`message-recovery`, host relaunch (server integration, plain `uv run pytest`):**
  `tests/server/integration/test_session_host_launch.py::test_message_relaunch_classifies_replacement_runner_liveness`
  distinguishes a replacement live on another replica from a failed launch
  with an old heartbeat or a local heartbeat. This controls liveness evidence;
  it does not drive an actual cross-replica host migration.
- **`message-recovery`, already-connected native runner (server integration):**
  `tests/server/integration/test_session_host_launch.py::test_relaunch_posts_session_init_before_forwarding_message`
  checks Claude and Codex first-input initialization, suppression of replaying
  persisted input, and reuse on the next message without repeating child recovery.
- **`message-recovery`, rotated Codex session (own environment):**
  `tests/e2e/test_codex_rotated_bridge_relaunch_e2e.py::test_rotated_codex_session_relaunches_into_its_bridge_directory`
  drives `/new` in real Codex, stops that session's host-launched runner, then
  sends a chat message to relaunch it. Chat and terminal replies must both
  reach the rotated conversation with retained or missing bridge state. Only
  model replies are scripted; no browser interaction is claimed.
- **`message-recovery`, SDK sub-agent (server integration, plain `uv run pytest`):**
  `tests/server/integration/test_sessions_child_sessions.py::test_sdk_subagent_recovery_skips_session_init`
  covers recovery during ancestor healing and during the final binding refresh,
  without initializing the SDK child's already-loaded session again.
- **`import-progress`:** run
  `tests/e2e_ui/sessions/test_import_sessions.py` for Settings recent imports,
  exact-ID imports, and the empty-landing entry point (mocked import responses).
  Run `tests/e2e_ui/sessions/test_import_progress_in_session_list.py` for a real
  isolated host reading transcripts, streaming to the server, leaving Settings,
  progress beside the sidebar heading, and clearing it on completion. Desktop
  and mobile cases follow the indicator back to the panel and verify that the
  content can receive clicks, including behind the mobile drawer boundary.
  `tests/e2e_ui/sessions/test_import_oversized_session.py` verifies recent and
  exact-ID imports through a real host when a transcript exceeds the tunnel's
  message cap; the batch summary links to all three sessions in the sidebar.
  Component coverage checks the full saved-session list for large batches, the
  visible failure list, the collapsed skipped notice, retry after navigation,
  and the "Import again" retry of a whole-import error. `web/src/shell/NewChatDialog.test.tsx`
  covers the landing import link and dismissal, including persistence after
  remount and unavailable storage.

- **`resume-imported` (own environment):**
  `tests/e2e_ui/sessions/test_imported_session_resume.py::test_imported_session_resumes_onto_chosen_local_host`
  covers the shared host picker with Claude. For Pi checkpoint conversion, run
  `tests/test_session_import.py::test_pi_import_retains_compaction_for_resume`
  with retries disabled; it covers legacy/current formats, retained tool pairs,
  images and missing boundaries. Imported images remain in readable history;
  resume snapshots use the same text-only representation as live Pi checkpoints.
  This is component coverage, not a running Pi session.
  For real Pi acceptance, create a session with enough history to compact,
  compact it, then add another turn. Import it using the CLI and Settings
  (exact ID and recent sessions), and check duplicate imports remain a single
  session. Resume onto an isolated host and send from both Chat and Terminal.
  Check that the full imported history remains readable and the original file
  is unchanged. With a recording provider, verify that the outgoing context
  contains the summary, retained context and later turns, omitting summarized
  raw turns. Record the Pi version and mock/live provider scope separately.
- **`recent-switcher` (manual Electron):** open at least six sessions, hold
  Control and press Tab to show the five most recent, cycle with Tab and
  Shift+Tab, release Control to switch, then reopen and press Escape to cancel.
- **`browser-storage` (real Electron, own environment):**
  `web/electron/e2e/desktop_cookie_isolation.e2e.js`. Sign into a site in one
  tab, open it in another tab and the agent browser, and confirm both are signed
  in. Another session should be signed out. Log out and refresh the same-session
  tabs; all should be signed out. Chrome cookie import needs a real Keychain and
  Chrome profile, so it is manual: sign into two sites in Chrome, open one in
  the pane, click the cookie button (in a narrow pane, More tools > Import
  cookies from Chrome), confirm the native prompt for all websites, and check
  both sites are signed in. In another session pick the current site
  as Site scope instead, and check the page is signed in while the unrelated
  site is not.
- **`canvas-workspace` (sidebar entry, project cards, chat, focus, and history):**
  `tests/e2e_ui/sessions/test_canvas_workspace.py::test_canvas_keeps_board_drafts_and_sidebar_while_switching_sessions`.
  Workspace open/close, independent focus, maximizing, and pane sizing on wide
  and smaller desktops:
  `tests/e2e_ui/sessions/test_canvas_workspace.py::test_canvas_stays_visible_when_workspace_opens`.
  Ownership filtering on desktop/mobile, grouping, feature gating, drag persistence,
  and live updates also run in
  `tests/e2e_ui/sessions/test_canvas_page.py`, with selection churn in
  `tests/e2e_ui/sessions/test_canvas_selected_highlight_persists.py::test_clicked_card_keeps_selected_highlight_across_live_updates`.
  The selection journey covers duplicate titles and a long list whose nodes
  move outside the rendered viewport after a live update.
  Unit tests in `web/src/canvas/canvasNavigation.test.ts` distinguish Canvas
  from similarly named routes under standalone and embedded mount paths.
  `web/src/canvas/CanvasWorkspace.test.tsx` verifies that dismissing a nested
  dialog with Escape preserves conversation focus and that resizing respects
  both panes' minimum widths; double-click restores and saves the default split.
  It also checks that the sidebar menu stays usable while the board is loading.
  `web/src/pages/CanvasPage.test.tsx` checks viewport
  translation across successive resizes, hiding, and restoring the pane,
  refitting untouched boards after card changes, and preserving queued viewports
  during rapid project switches and resizes. `web/src/shell/AppShell.test.tsx`
  verifies Workspace's saved open/closed choice across card changes.
  `web/src/hooks/useConversationRedirect.test.tsx` delivers session replacement
  events and checks the same board, query parameters, and replaced history under
  standalone and embedded routes.
- **`canvas-session-health` (card selection and direct session links):** component
  tests in `web/src/hooks/useActiveConversationId.test.tsx` cover standalone and
  embedded session routes, switching cards, and returning to the board.
  `web/src/hooks/RunnerHealthProvider.test.tsx` and
  `web/src/hooks/SessionUpdatesProvider.test.tsx` verify that a Canvas session
  outside the loaded sidebar pages enters health polling and the live watch
  set; changing cards updates the watched session and encoded temporary ids
  are excluded.
- **`canvas-mobile` (deep link, back button, and reload):**
  `tests/e2e_ui/sessions/test_canvas_workspace.py::test_canvas_deep_link_and_mobile_return_keep_the_project`.
  At phone width and just below the desktop breakpoint, the journey compares the
  hamburger with an ordinary session, opens navigation from both Canvas views,
  and returns to the selected project.
- **`canvas-navigation` (collapsed/expanded, Usage enabled/disabled):**
  `tests/e2e_ui/sessions/test_canvas_creation.py::test_canvas_uses_standard_sidebar_navigation`.
  The journey compares the toggle's icon, position, and size with an ordinary
  session, previews and opens navigation, and checks that split and focused
  conversations retain one toggle. It compares destinations and returns through
  Canvas, then reloads to confirm the selected project remains remembered.
  macOS title-bar clearance, sidebar opening from the titlebar toggle or mobile
  hamburger, and conversation focus/return at wide and narrow widths run in
  `tests/e2e_ui/sessions/test_canvas_workspace.py::test_canvas_controls_clear_the_macos_titlebar`.
  This Chromium journey emulates the macOS preload bridge and user agent; it
  verifies the app's layout around the title bar, not native traffic-light rendering.
  `web/src/embed.test.tsx` checks that the compiled Canvas clearance selector
  matches the embedded app's Mac scope root. For an embedded desktop build,
  enable Canvas only in the isolated test host, enter through the sidebar and a
  Canvas deep link, then collapse/preview/reopen navigation and focus/restore a
  session. Check that the Canvas heading and restore control stay below the
  native title bar at 14px/16px host roots and 80%, 100%, 110%, and 125% page zoom.
  `web/src/shell/ChatHeader.test.tsx` checks the shared toggle's desktop/mobile
  icons, peek cancellation, and hover/keyboard tooltip behavior.
- **`canvas-create` (Main/project plus button, desktop/mobile):**
  `tests/e2e_ui/sessions/test_canvas_creation.py::test_canvas_plus_creates_session_on_the_selected_board`.
  The composer uses a fixture host; session creation, binding to the isolated
  runner, and the mock-backed first reply use the real server. Temporary-id
  replacement, server-first creation, feature gating, and failed-create draft
  recovery also run in `web/src/shell/NewChatDialog.flow.test.tsx`.
  Stale temporary routes return to their board in
  `tests/e2e_ui/sessions/test_canvas_creation.py::test_stale_canvas_creation_url_returns_to_its_board`;
  ordinary sessions still return to the new-session page in
  `tests/e2e_ui/sessions/test_canvas_creation.py::test_stale_regular_creation_url_returns_to_new_session`.
- **`view-options`:**
  `tests/e2e_ui/sessions/test_sidebar_view_options.py::test_harness_grouping_persists_across_reload`
  (desktop and narrow-browser navigation, with every Grouping option inside the viewport),
  `tests/e2e_ui/sessions/test_sidebar_view_options.py::test_grouping_and_show_toggles_persist_across_reload`,
  `tests/e2e_ui/sessions/test_sidebar_view_options.py::test_tooltip_fetches_repo_and_pr_only_when_opened`,
  `tests/e2e_ui/sessions/test_sidebar_view_options.py::test_created_ordering_persists_and_flag_off_uses_updated`
  (the flag-off case disables it by patching `GET /v1/info`). Unit tests in
  `web/src/shell/Sidebar.test.tsx` ("sidebar_grouping_ui release flag") check
  that the flag-off sidebar ignores stored view options; "Sidebar view options"
  covers the phone-layout submenus opening in place with their back row.
- **`project-show-more`, folder load errors:** component tests in
  `web/src/shell/Sidebar.test.tsx` ("offers a retry instead of the empty state
  when a folder's fetch fails", "keeps a folder's listed sessions alongside the
  retry when its fetch fails"). By hand, block the folder's
  `GET /v1/sessions?project=` request in browser devtools and expand the folder:
  expect "Couldn't load sessions." with Retry. Unblock it, click Retry, and
  expect the folder's sessions to replace the error.
- **`project-show-more`:** no browser test drives it. Component tests in
  `web/src/shell/Sidebar.test.tsx` ("Sidebar project Show more") cover paging,
  the next server page, the slide and its reduced-motion skip, the open-session
  reveal, row-menu filing leaving the listed rows as they are, the
  hidden-session badge, and the ⌘[ / ⌘] hotkey;
  `web/src/shell/Sidebar.shiftSelect.test.tsx` covers shift ranges, bulk
  actions, and bulk filing. The Settings → Appearance → Sidebar controls are
  covered by the Sidebar tests "lists the configured number of sessions per
  Show more click", "lists every session and auto-loads more pages when
  folders list all sessions" and "lists and reorders every member of a
  Custom-order folder listing all sessions", `web/src/pages/SettingsPage.test.tsx`
  (defaults, invalid counts, reload, reset),
  `web/src/lib/projectFolderPaginationPreferences.test.ts` (storage and the
  legacy `omnigent:project-folder-pagination` migration), and
  `web/src/lib/settingsPortability.test.ts` (export/import). By hand: create a
  project (`POST /v1/projects`), file six or more sessions into it with
  `PATCH /v1/sessions/{id}` and `project_id`, one second apart so `updated_at`
  orders them, then expand the folder and click Show more. In Settings →
  Appearance → Sidebar, set "Sessions to show before "Show more"" to 3: the
  folder lists three rows and each Show more adds three. For the switch, file
  more than 20 sessions (one server page) and turn off "Collapse project
  sessions behind "Show more"": the open folder lists every loaded session with
  no Show more, and scrolling to its end loads the next page. Load more stays
  under the folder while pages remain; after three automatic loads (the default
  budget), further pages need a click on it. Turn the switch back on for the
  saved count plus Show more.

For the desktop Close shortcut, select a side-chat tab in an ordinary
session and press Cmd/Ctrl+W. Only that side chat should close; the parent and
siblings stay open. If stopping the side chat fails, its tab, draft and queued
messages must remain. A narrow desktop window keeps the rail, so the shortcut
behaves the same there.
Native accelerator delivery requires an Electron run; component tests cover
selection, visibility, and stop failure.

Own-environment sibling CUJs: `uv run --no-sync pytest
 tests/e2e_ui/sessions/test_sibling_sessions.py --ui-skip-build --reruns 0`.
This uses real replicas/hosts/runners with local sandbox allocation and a scripted
model. It covers desktop kebab/right-click/header and mobile long-press/header
composer navigation, shared/fresh compute, pin/project/fork actions, archive/undo,
and survivor messaging after representative deletion. It also checks that expanded
family rows hide actions when not hovered, deletion keeps peers nested before the
server responds, and only the representative offers family-wide pin actions. Set `OMNIGENT_DEMO_DIR`
outside the checkout to retain recordings.
The component tests in `web/src/shell/HeaderConversationMenu.test.tsx` and
`web/src/components/KeyboardShortcutsDialog.test.tsx` cover Cmd/Ctrl+Alt+A and
its discoverability.

- **Pending input from a space:** `web/src/spaces/host/SpacePendingInputPopover.test.tsx`
  (the arming rule and answering), `SpaceFrame.test.tsx` ("the viewer's sessions waiting for
  input": consent, show after a click, confirmed close, mirrored prompts, cancelled calls) and
  `whereWasITemplate.test.ts` (status from the poll, Answer from the report). By hand: with
  `OMNIGENT_FEATURES=spaces`, follow the Where was I path above with a session waiting on a
  question or an approval, answer it from **Answer**, and check the session and the Inbox;
  then answer another from the session and check **Answer** goes from the space.
- **Stopped evaluations in the space templates:** `hillClimberTemplate.test.ts`, `bugBurndownTemplate.test.ts` and `kpiKeeperTemplate.test.ts` (recovery shown only after a finished evaluation) and `templateKit.test.ts` (`latest action`). By hand: with `OMNIGENT_FEATURES=spaces`, make a Hill climber and name a target; reload while its evaluation runs, and **Evaluate again** and **Pick a different target** stay unavailable. Then end the evaluation before its verdict and reload: its failure text and **Evaluate again** appear.
- **`spaces`:** `tests/e2e_ui/spaces/` drives Where was I, pending input, and unbuilt
  drafts (Resume building, leave, reload, Discard) and the direct Build
  (`test_space_build_direct.py`: Build starts the session and opens it). `web/src/shell/AppShell.test.tsx`
  ("space full screen contract") renders the real shell: an in-app open keeps the
  sidebar as it was, and a fresh link leaves it as it was too. `web/src/spaces/host/spaceSession.test.ts`
  (same name) covers actions staying full screen and the Create session menu;
  `web/src/spaces/ui/SpaceRailTabs.test.tsx` covers the tabs, New → Space and
  full screen, and `web/src/spaces/ui/SpaceOpenSessionButton.test.tsx` the menu.
  By hand: start a local server with `OMNIGENT_FEATURES=spaces`, create a space
  from the Spaces page, open it from the sidebar pin (sidebar stays) and from its
  copied link in a new tab (sidebar stays as it was; the space opens in the mode last chosen for it).
  Ask a session to reply with the copied link and click it in the reply: the space opens in the
  app, while a Ctrl- or Cmd-click opens the copied URL in a new tab. With
  `OMNIGENT_FEATURES=spaces,workspace_sidebar_v2` the same steps show the space as a
  tab of the tabs sidebar (`WorkspaceTabsPanel.spaces.test.tsx`,
  `tests/e2e_ui/spaces/test_space_tabs_sidebar.py`). The templates' own buttons send
  actions to the space's session the same way: Data story's **Find stories in my
  work** (before a story exists) and **Refresh data**; `web/src/spaces/templates/*.test.ts`
  drive them. Hill climber's preview shows an example with controls off; **Use
  template** creates a space where a person picks a target, reviews the plan,
  starts the climb with **Go**, and answers approvals, questions or blocked tasks
  through **Answer**, which shows the asking session's own prompt. Before starting, **Pick a different
  target** → **Discard** removes the target and its plan; a not-climbable target
  can take more context via **Re-evaluate**. When a previously picked suggestion
  is left without a target, **Offer again** makes it available. **See an example climb** opens sample
  data; **Suggest more** requests hypotheses and the **Add** box adds the person's
  idea. **Pause**, **Resume**, **Stop**, and **Climb further** request state changes,
  including continuing a finished climb. Its template tests cover these actions.
  KPI keeper's preview shows an example watch with controls off; **Use template**
  creates a space where a person picks a KPI, reviews the watch plan, and starts
  the watch with **Go**. **Watch this** picks a suggestion, **Measure now**
  requests one pass, and a change card's **Investigate** opens an investigation
  (its **Open investigation** link returns to the worker session) while
  **Ignore** and **Dismiss** triage it; **Dismiss** confirms that it withdraws
  the change's open questions, and a triaged change's tasks leave **Waiting on
  you** and offer no **Answer**. The chart's **Table**/**Chart** switch flips
  between the plot and the pass list. **See an example watch** opens made-up
  data in the picker, and **Back to picking a KPI** returns from it. Before
  starting, **Pick a different KPI** → **Discard** removes the KPI and its plan
  and puts a picked suggestion back as **Saved** in the picker; a not-workable
  KPI can take more context via **Check again**. **Pause** stops after the
  current pass; **Resume** continues, **Stop** (after its confirmation) wraps
  up, and **Watch again** continues a stopped watch. Its template tests cover
  these actions, including the copied-space Resume and Pause.
  Once a story is built, Data story drops its "How this works" guide. Neither Data
  story nor Where was I has a way back to an earlier look on the page; the space session restores one
  when asked or when a design fails to draw. Their scheduled refreshes (Data story weekly
  on Monday, Where was I daily) come from the space's **⋯** → **Create automation**;
  `web/src/spaces/ui/SpaceToolbar.test.tsx` covers it.

## Gotchas

- UI flag overrides require a known server identity and reported flags. Turning
  QuickPick off suspends the other overrides and hides the header flag. The flag
  is also absent where the app header is hidden, including the desktop terminal
  push panel.
- Family membership is owner-only navigation context, not a sharing grant.
  Siblings start private even if the source has readers. Sharing the source,
  even with edit access, does not block creating siblings. Shared viewers see
  flat rows.
- Families are bounded to 100 retained members, including archived members.
  Use the row chevron to **Collapse session family** or **Expand session family**.
  Desktop title placement removes that chevron across sidebar lists; use the
  session title menu to switch family members, including in Archived.
- Nested creation and same-sandbox fork selection are enabled by default.
  Set `OMNIGENT_FEATURES=-sibling_sessions` to disable them and reload the UI.
  Opening a saved **Add nested agent** link while disabled or on an older server
  shows an unavailable message instead of a composer that cannot submit.
- If the source disappears after a rejected create, **Continue in a new session**
  carries the recovered prompt and attachments into the ordinary composer.
- Sandbox expiry and explicit whole-host destruction remain separate from
  deleting one session. Shared compute means a shared filesystem, not history.

- Existing side chats on separate runners must still be closed individually.
  Hostless CLI Stop keeps its existing per-conversation behavior.
- Starting a side chat after its parent stopped relaunches the parent. The new
  chat shares that replacement runner and stops with the parent again.
- A side chat has no host of its own. When its shared runner is gone, recovery
  goes through the parent. It requires edit access to the parent and, as for
  attaching a runner, ownership of the parent's runner. Another editor gets an
  error saying the parent runs on another user's runner, and their side chat
  stays unbound.
- Ask in side chat reuses only a visible, writable tab belonging to the current
  parent. Hidden, ended, and currently starting tabs are ineligible; another
  selection opens a new unsent tab. Ended chats do not offer Reply, and a
  read-only parent composer offers neither Reply nor Ask in side chat.
- A phone-width browser run does not prove the mobile side-chat drawer in the
  embedded web app or the native apps. Both style the drawer only inside the
  app's own page area: placed outside it, the drawer stays off screen when
  embedded and sits under the status bar in the native apps.
- Canvas is feature-gated, including conversation deep links. Its browser
  tests enable that flag explicitly; they do not enable it on a deployed app.
- Canvas entry collapses navigation once. Selecting another card must not
  collapse navigation that the user has manually expanded. Card dragging must
  not open a session. Workspace must not hide the canvas or change session
  focus; both panels resize to leave room for the conversation controls.

- Browser storage sharing is limited to one desktop window and app run;
  restarting the app clears it. Closing an individual tab does not.
- Archive and unarchive exist on the row, in bulk selection, and in the header
  menu. A fix to one of these does not reach the others; check each, and check
  that the undo toast restores the session.
- The header menu of an archived session must offer Unarchive, not Archive.
  Open an archived session directly to see it.
- The worktree prompt appears only when the server advertises worktree cleanup
  and the session has a worktree. A remembered answer skips it on every later
  archive; reset the choice in Settings → Git before re-testing.
- Forking copies files and images into the new session. After a fork, open the
  forked session and confirm the image still loads; the transcript text alone
  does not prove the file came along.
- Databricks Sandbox, Arclet, and managed sources fork to connected hosts and
  every offered sandbox provider, including shared sessions. Workspace
  recovery offers connected hosts only. Verify a managed sandbox fork with
  `tests/e2e_ui/fork_session/test_fork_managed_sandbox.py::test_fork_onto_managed_sandbox_with_no_host_online`.
- A custom agent outlives its sessions: forks of your own sessions share it,
  and forking someone else's session gives you your own copy. Appearing in the
  picker does not prove the fork API accepts it; check the bound agent after
  navigation.
- A copied web transcript does not prove the native CLI received that history.
  Native variants of the agent-switch test skip without `LLM_API_KEY`; record
  those skips and use a configured test harness before claiming native coverage.
- Continuing in another directory preserves conversation history, not files
  from the missing workspace. A new worktree starts from the `HEAD` of the
  chosen repository's main checkout, never from the missing worktree's branch.
  Existing worktree recreation and sandbox creation belong to the ordinary fork
  dialog, not this recovery action.
- The reconnect command depends on why the session stopped (host offline vs. a
  stranded local session vs. a sandbox). Reproduce the reporter's reason, not
  just any stopped session.
- A web-composer message to a native session whose host is offline waits as
  "Waiting for host" instead of becoming a failed turn (see
  [Composer](./composer.md)). The offline-host recipe posts through the API,
  which still records the failed turn.
- The desktop app's direct reconnect is not available in a browser; a browser
  shows the command instead.
- Tests marked "own environment" fail under `verify-env run` with an explicit
  message. That is expected; run them with plain `uv run pytest`.
- Custom positions apply to loaded rows: a session moved up from deep history
  takes its place again once its page loads. History loaded after Custom started
  follows Created or Updated until a move below it saves those positions. A move
  made while Created or Updated is selected starts Custom over from that list. Each
  tab reads the saved order once, so another tab's change shows after reload and
  the last tab to save wins. Only your own live sessions can be dragged; shared
  and archived rows keep their Custom place but can't be moved.
- Grouping and ordering apply to the loaded pages only: an older session joins
  its group once it is paged in. Grouped views hide Projects, so dragging a
  session onto the list never removes it from its project there.
- The rail's **Automations** tool lists every automation filed under the project,
  including ones shared with you. It is not the **Connections** menu, which summarizes
  the project's connection rules and Slack links.
- Without `scheduled_task_shared_with_me` the panel lists only your own automations
  and shows no notice that shared ones are missing.
- A trigger automation (continue-session, with a trigger prompt) reads "Runs when
  new items match" and its ⋯ menu has no **Run now**. A paused automation keeps
  **Run now** in its menu, as on the Automations page.
- Rows carry no cost, spend, latest output or failure streak. A failed last run
  shows a red ⚠ and nothing more; the Paused pill shows only for a paused automation.
- An automation that appears in both lists shows once, as the caller's own row.
