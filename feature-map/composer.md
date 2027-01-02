# Composer

The composer is where a user writes a message and chooses how the agent runs
it. The main surfaces are the in-session composer at the bottom of a chat
and the new-session composer on
the landing page. Both show a model/effort pill with a hover tooltip, open a
configuration menu for harness, model, reasoning effort, and permission mode,
and accept attachments and slash commands. The in-session composer also queues
and steers messages while the agent is busy.

Side chats have their own composer. Supported generic side chats reuse the
model/effort picker before their first message and for later turns; changes
apply only to that side chat. See the [side-chat settings recipe](sessions.md).

## Sub-features

- `codemirror-input`: behind the `chat_composer_codemirror` release flag (off by
  default; enable it with `OMNIGENT_FEATURES=chat_composer_codemirror` on the
  server), the main chat's message box is a CodeMirror editor. It takes plain
  text, scrolls inside the box when the draft is taller than the cap, and keeps
  the same send, history, and completion keys. Side chats and New Chat follow
  the same choice. Mobile widths always use the plain text box. It also stays
  while the editor loads, and stays if loading fails; a failed load retries on
  window focus, at most once a minute. In this editor a paste of files adds each
  file to the tray and puts a chip for it at the caret, named after the file it
  sends as. A plain-text paste of 40 lines or 4,000 characters becomes a
  `pasted-text.txt` file and chip. The tray decides what is sent: deleting a chip
  (Backspace, undo) keeps its file, and a tile's X removes the file and leaves its
  chip's `@name` as plain text. Chips show in the main chat and New Chat;
  side-chat pastes go to the tray only. A draft that leaves the editor (switching
  sessions, a new-session handoff, a recovered send) keeps its tray files, and
  chips come back as plain `@name` text.
- `reply-quote-cards`: with the CodeMirror editor (see `codemirror-input`),
  selecting text in a chat message and choosing **Reply** quotes it in the main
  chat's one editor, each quote a card on a line of its own. Arrow keys step over a card, and the caret never rests on one. Backspace
  at the start of the line after a card, Delete at the end of the line before
  it, or the card's X removes it; undo brings it back. After Reply the caret is
  on the empty line under the new card. Copy, cut and drag give a quote as `> `
  markdown, and a readline kill (⌃K, ⌃U, ⌃W) stops at a card. Message-text
  setters, including slash-command clears, `/side`, and attachments, change only
  the tail; recall and send replace the whole draft. Removing a card takes its
  line and a blank line that only separates it,
  and keeps the text around it as shown, so the text above and below joins with
  one line break; the textarea joins them with a blank line, so the sent text
  can differ. Discarding a dictation puts back the text from before the take
  only when nothing else edited the draft during it. A draft saved on one engine
  restores on the other. An engine switch keeps a caret that is in the text
  after the last card; one anywhere else goes to the end of the draft. When a
  take ends, focus goes back to the editor. Only the main chat has the cards:
  side chats, and the textarea, keep one input per quote.
- `touch-targets`: native iOS/Android apps and browsers with a coarse primary
  pointer and no hover use at least 44 CSS-pixel composer controls and menu rows.
  The layout adapts at phone, tablet, and desktop widths; mouse browsers retain
  compact controls regardless of viewport width.
- `prompt-link`: opening the new-session page with `?prompt=`
  fills an editable draft without starting a session. The consumed prompt is
  removed from the URL while other query parameters and the fragment remain.
  A new link replaces a parked draft; subsequent edits survive navigation.
  **Copy message to new session** opens it with a one-time `?handoff=` token
  instead, naming an in-memory copy of the message's text and attachments. That
  copy replaces the whole parked draft, even with no text or no attachments; the
  token leaves the URL and is released once the composer takes it. An agent
  suggestion's action button in the Inbox uses the same handoff with the action's
  prompt, so the viewer edits and sends it. An action with `target: "source_session"`
  does not open the composer: it sends its prompt as the viewer's message to the
  posting session, in place (see `automation-failures.md`). Omni Advisor
  items never carry that target (the server refuses it) and keep the composer handoff.
- `offline-hosts`: the new-session host picker keeps other offline hosts collapsed,
  revealing five at a time in server recency order in a scrollable list. The selected
  offline host and desktop reconnect action stay visible. Closing the menu resets it.
- `pill-tooltip`: hovering the pill shows one tooltip with Harness, Model, and
  Connection rows (plus effort when the harness has it).
- `agent-name-pill`: when New Chat's pick is a named agent rather than a
  harness's stock wrapper (a custom agent on Codex, say, whether it sits under
  Agents or Harnesses), the pill names the agent before its model and effort,
  and its tooltip shows Agent and Harness rows. Bare harness picks keep the
  glyph, model and effort only.
- `pill-tooltip-suppressed`: the tooltip stays hidden while the model picker is
  open and does not reappear when the picker closes.
- `pill-opens-config`: clicking anywhere on the highlighted pill label opens the
  configuration menu.
- `host-tooltip`: hovering the host chip shows a tooltip styled like the pill's
  with Host and Status rows, hidden while the host menu is open. States:
  connected, disconnected, asleep (resumable managed host), unknown, no host,
  and a launching or failed sandbox with its stage; before launch also a
  selected sandbox and connecting.
- `model-picker`: lists the host's live model catalog, highlights the current
  model, and keeps the selection. Long catalogs scroll inside a compact menu
  capped at 40% of viewport height, between 20rem and 36rem, and never taller
  than the available space.
  Ctrl+Shift+M opens it in both composers.
  Hovering a row shows the model ID it launches, except when the label already
  shows it and on the Fusion row.
  A catalog of ten or more models adds a search box above the list that stays
  visible while scrolling. When it spans several creators, models group under
  collapsible headings with counts (Anthropic, OpenAI, Google, Moonshot AI,
  Z.ai, ..., Other models), and the selected model's group opens. The heading
  names who made the model, not who hosts it: Claude on Bedrock is Anthropic,
  GLM on Databricks is Z.ai. Search matches names, IDs, and creators and shows
  matches inside collapsed groups. Same-named rows from different hosts show
  the host. Shorter or single-creator catalogs stay a flat list.
  States: catalog loading, delayed catalog,
  alias vs. full model ID, refused switch (the pill keeps the applied model),
  a managed sandbox launching before its host is bound (its provider's default catalog),
  long mixed catalog (grouped), search with no matches, unidentified models
  (Other models).
  Equivalent model-ID spellings use the catalog's display name consistently,
  including case, gateway-prefix, and version-punctuation differences; context
  variants keep their own labels and checked rows, including in side chats.
  ACP sessions (`acp:` agents and builtin ACP harnesses such as Antigravity ACP)
  list the deployment's curated models when there are any, else the models the
  agent itself offers, available after its first successful turn.
- `effort-picker`: reasoning effort for harnesses that support it (Codex, Claude,
  Pi, Devin). States: available, unavailable placeholder, max/ultra levels, refused
  change (the pill keeps the applied level).
- `side-chat-settings`: the side-chat model/effort pill uses the same catalog
  and capability rules. Draft selections apply when the child is created;
  live selections update that child's session. A live Claude picker follows
  the runner's reported model if a requested change is refused. Native Codex
  side chats show these controls after creation; selections apply to the next
  turn without changing the parent;
  older runners hide these controls.
- `project-session-defaults`: Project settings store a default agent and, for
  Claude Code, Codex, and Pi, a default model and reasoning effort; the
  new-session composer opened in that project (`/?project=<name>`) starts with
  them. Picking an agent with another harness clears the saved model, effort and
  default permission mode; another agent on the same harness keeps them. A
  project created with a repository seeds its sandbox provider and
  repository into a sandbox pick, and a managed create without those fields takes
  them from the project. A malformed saved repository (for example a legacy bare
  string) is ignored. The Fork dialog and CLI, API, and scheduled creates don't apply model
  or effort. Factory settings show **Repository** on a sandbox and **Working directory**
  on a local host. A sandbox catalog offers its repositories and **Provider default**;
  without a catalog, use the free-form URL/GitHub picker and optional branch.
  **Clear branch** removes a saved branch only after Save. States: no default, a Codex
  effort the pinned model lacks (or, with no project model, the remembered
  model lacks), an explicit composer pick, remembered Smart Routing, another
  agent chosen, and a configured agent that picker curation
  (`restrict_to_agent_names`, see `native-harnesses.md`) does not offer, which
  New Chat reports as unavailable until the user picks an offered agent while
  project settings keeps storing it.
- `project-system-prompt`: Project settings' **System prompt** (up to 8,000
  characters) is added to the instructions of every session filed in that
  project, for its owner only, behind `default_system_prompt`. Agents can't set it.
- `project-factory-slack-links`: **Connections → Slack → Open** shows linked
  channels to project readers when Factory and beta storage are available.
  **Connection details** starts collapsed. The owner, or a Manager on a team project,
  gets **Link channel**, **Pause**/**Resume**, **Repair** and immediate **Disconnect**
  via the server’s `creator_controls`; `slack_connection_available` hides only new linking. **Show more**
  pages through links; failures show **Retry** and retain existing rows and the
  form draft. A direct connection link selects its row without granting access.
  Unavailable settings make no Slack-links request.
- `config-cycle-hotkeys`: Ctrl+Alt+M cycles models and Ctrl+Alt+E cycles effort
  in both composers (Ctrl on every platform). The relevant menu briefly opens
  with the selected choice highlighted, preserving draft and input focus. In an
  existing session, cycling stages choices locally and applies only the final
  choice after two seconds without another press. Enter applies immediately
  without sending the draft; Escape cancels. Wrapping back to the applied choice
  sends no change. Before launch, choices update the local launch configuration.
  Choices follow menu order and wrap, skipping unavailable options.
  States: default, model-specific effort, staged/pending/refused changes, read-only,
  unreachable, smart-routing effort disabled, terminal/editor focus untouched.
- `effort-terminal-mirror`: an effort change typed in the Codex terminal shows
  in the composer, and a composer pick is not reverted by later terminal turns.
- `permission-mode`: the harness's native approval modes; the current mode is
  marked and the choice persists. For Codex, New Chat offers Default (Codex's own
  default or the user's Codex config), Ask for approval, Approve for me, Full
  Access, Read Only, and Bypass approvals & sandbox; a running session offers
  Ask for approval, Approve for me, and Full Access.
  With Smart Routing as the harness, New Chat offers Auto review (the default:
  the routed CLI starts in its automatic-review mode) and Manual, which sends
  `automatic_approval: false` so the server starts the routed CLI in its explicit
  manual mode (Claude Code `--permission-mode default`, Codex Ask for approval)
  rather than whatever the CLI's own settings default to. The pick is
  remembered under `smart-routing`; servers without the choice show the locked
  Default row and receive no field.
  For Genie, New Chat offers Genie's own rows: Ask for approval, Approve for me,
  and Full Access (the default, matching a session that names no mode), on hosts
  and sandboxes alike. An unsaved custom agent starts only in Full Access. A
  running Genie session keeps its mode and shows no chip.
- `permissions-command`: in Codex native sessions, `/permissions` opens the
  composer's approval-mode menu instead of Codex's own popup. Other sessions,
  including Claude Code (whose `/permissions` edits tool rules) and Devin, don't
  list it and send it as text. States: non-owner or change in flight (error, no
  menu), arguments rejected.
- `permission-mode-hotkey`: Shift+Tab in the in-session composer for Claude,
  Codex, and Devin native sessions steps through every mode in the chip's menu,
  including Full Access and Dangerous, wrapping while the chip is clickable. States:
  slash/mention menu acting on Tab, chip disabled, session in a mode the chip can't switch back to
  (Codex read-only, Claude Don't ask; menu only), change in flight (Shift+Tab
  holds focus without sending another request; Tab still moves focus forward), change
  refused or failed (next press moves past it, or retries it when it is the only
  other mode), no other mode (native focus move, no
  `aria-keyshortcuts`).
- `plan-mode`: the + menu's Plan row turns on plan mode. For Codex it can be
  armed on the new-session composer before the first prompt (a "Plan mode"
  badge), and the session starts in Codex's own Plan mode. States: armed,
  cleared by an agent switch, unavailable for Smart Routing and unsaved custom
  agents, and a connected host too old to start Codex in Plan mode (create refused).
- `managed-mcp-picker`: choose administrator-configured services before launch
  on a host or sandbox. States: loading, empty, error/retry, selected, unavailable,
  remembered selection, explicitly none, restored connection needing sign-in.
- `managed-mcp-sign-in`: selecting an unconnected service opens inline sign-in;
  selection and launch wait for success. States: connected, pending, cancelled,
  failed, popup blocked, Databricks workspace prompt, bearer token needed.
- `slash-menu`: typing `/` opens commands and skills with keyboard navigation.
  Rows show a one-line description. When the pointer or keyboard highlight rests
  on a cut-off row for 400 ms, a scrollable tooltip shows the full text;
  PageUp/PageDown page through a tall one while the composer keeps focus. The
  tooltip fits within the viewport width, and on touch screens the highlight
  doesn't open it.
  The main composer lists its full built-in set and the session's skills; a live
  side chat offers a narrower menu — `/help` plus the session's skills. A built-in
  such as `/help` is handled locally; a recognised skill routes through
  `slash_command` so it runs on an in-process harness. A built-in the session
  doesn't offer (e.g. `/compact` or `/model` where gated off) is not handled
  locally: a skill of the same name runs, otherwise the text is sent. `/side`
  is the exception: outside Codex native it always opens a side chat. Where it is
  offered, a bare `/side` opens an empty side-chat tab at once on every harness,
  and its first question creates the side chat; `/side <question>` creates it
  before the tab opens. A native terminal side chat shows no menu and sends slash text to the vendor TUI.
  With reply quotes attached, the menu still opens in the main composer's last
  text field (not yet in the CodeMirror editor, whose one document holds the
  quote cards). Built-ins handled locally leave the quotes in the draft, except
  `/side`, which creates the side chat with the quotes as its question. A skill
  or other command sent to the harness leads the message, followed by the quotes
  and the text around them. A skill that can't be sent yet, such as while the
  host reconnects, stays in the composer. If a quoted skill fails before it is
  posted, a policy denies it, or the server refuses it before forwarding it, its
  draft returns with the quotes; after a lost runner or an unanswered post it may
  have run, so it doesn't. Unknown slash text, or a command in a draft
  that also carries attachments, mentions or review comments, keeps its place
  after the quotes.
  Claude Code and Codex native sessions offer `/clear` only when `/v1/info`
  lists `clear` in `session_event_types`; claude-sdk sessions only when it
  reports `session_claude_sdk_clear`. Otherwise a typed `/clear` goes to the
  harness as text. A claude-sdk `/clear` continues in a new, empty session on
  the same machine and the view follows it. With forwarded turn caps on, a
  native `/clear` is refused while a forwarded Slack request is still queued
  in the session, and a `/clear` whose new session couldn't be created leaves
  the old session able to take capped requests and `/clear` again. States:
  loading, error/retry, unavailable while disconnected, and an incomplete
  catalog.
- `model-argument-menu`: behind `chat_composer_codemirror`, once the CodeMirror
  message draft reads `/model ` (the command menu completes it with its space),
  an inline list of the session's models opens above the input. Rows are the
  catalog ids the typed command would apply faithfully — ids with whitespace,
  the reset keywords and Fusion pairings are left out — plus a **Default** row
  where the session can go back to the agent's model. The current model is
  checked (not while Smart Routing is on). Typing filters, with an exact id or
  name first, then prefixes, then substrings. A typed filter highlights the
  first row; with no filter nothing is highlighted until an arrow (or
  Ctrl-N/Ctrl-P) picks a row. Enter on a highlighted
  row runs `/model <id>` exactly as typing it would; with nothing highlighted it
  submits the typed text. Tab fills the draft without submitting, and Esc hides
  the list until the draft changes. There are three ways in: typing `/model `
  (the command menu adds the space), a bare `/model` sent with Enter — from the
  key or the Send button — which opens the list instead of the settings dialog.
  A draft carrying message context (reply quotes, attachments, @-mentions or
  review comments) gets neither the list nor that intercept; it sends as today.
  The standard textarea keeps today's behaviour.
- `command-and-shell-tint`: in the main chat, side chats, Canvas grid cells
  and the new-session composer (textarea or CodeMirror), a leading known
  command or skill is tinted (the main chat's built-ins in any case, as they
  run) and an unknown `/word` is not; the sent bubble keeps the tint, except
  for a message relayed from another session. In Claude Code and Codex native
  sessions a leading `!` is tinted with a "Shell command" hint (Codex skips
  leading whitespace and treats `!!` as text). States: known or unknown
  command; quotes or attachments (no tint); shell mode; refused shell send,
  with the reason as the hint and the draft kept (an @-tag, review comments, a
  reply quote, or a Codex non-owner, whom the server would reject); permission
  still loading or a pending Codex side-chat tab (no shell mode). See the
  [native shell recipes](native-harnesses.md#driving-it-with-the-repro-environment).
- `goal-command`: in sessions with a Goal control, bare `/goal` or its slash-menu
  row opens the same dialog as **+ → Goal**. `/goal <objective>` keeps its
  existing message path. Sessions without the control keep sending the text
  or invoking a same-named skill. States: no goal, existing goal, read-only.
  Drafts with attachments are sent as ordinary messages and do not set a goal.
  Leading `/goal` takes precedence over a same-named slash skill; inline goal
  skills and Codex native `$goal` skills remain available. For plain-text drafts
  without mentions or review comments, including a goal typed after reply quotes,
  mixed-case and newline-separated goal commands use the same canonical message
  path. Drafts carrying that context retain their existing handling.
  In Codex native Chat, the goal indicator follows commands and native goal
  changes without reopening the dialog. Sending an objective or resuming native
  activity promptly retries the goal while setup finishes. Automatic refresh
  runs while the runner is online and Chat is visible, without starting an idle
  native session. Failed or unavailable reads keep the last goal and slow down
  refreshes; returning to the tab retries immediately. Confirmed deletion clears
  the indicator. Opening the dialog shows read errors, and goal creation and
  editing remain available while runner status is offline or unknown.
  Refreshes preserve edited dialog fields while untouched fields follow current
  goal state. Reopening or switching sessions discards old drafts, including when
  the opening read fails. Earlier reads and updates cannot replace another
  session's goal fields. Reconnecting retains this session's last goal, edited
  fields and operation errors in the same open dialog. A fresh goal response
  releases opening-read loading even if an earlier read is still pending.
  A pending Save, Clear, Pause or Resume stays busy after closing and reopening
  the same session until the request and its refresh attempt finish. An
  acknowledged Clear removes the indicator even if the dialog was closed and
  the next refresh fails. Other sessions remain independently editable.
  A timed-out update may already have taken effect; refresh the goal before
  retrying.
  Older runner versions may leave the indicator stale after clearing a goal
  in the native terminal, or show a read error when no goal exists. Inspect the
  native goal, then update and reconnect the session's owning runner on its
  existing host/workspace binding and refresh. Repeating refresh against the
  same older runner cannot resolve this ambiguity. With older servers, an
  unavailable session can also appear to have no goal. See the
  [Goal API compatibility notes](../omnigent/server/codex-API.md) for version
  requirements. In Claude Code native sessions, **+ → Goal** and `/goal`
  send Claude Code's built-in `/goal <condition>`; the composer shows no goal
  indicator, and progress appears as ordinary agent work in the conversation.
- `slash-rewind`: in claude-sdk and Claude Code native sessions, `/rewind` opens
  a searchable list of the session's prompts, newest first. Choosing one
  continues the conversation in a new session holding only the history before
  that prompt, on the same host, workspace and runner, with the prompt back in
  the composer to edit, attachments included; the original session keeps
  everything and links to the new one. Workspace files are not rolled back.
  The picker reads the newest prompts first and offers **Load older prompts**,
  which stays while searching. Offered only when `/v1/info` reports
  `session_rewind`; otherwise a typed `/rewind` is sent as text, or runs a
  custom command of that name (likewise `/clear`). States: loading prompts,
  prompts failed to load, no prompts, older prompts loading or failed, refused
  while a turn runs or with neither a usable runner nor a saved host binding
  (error under the composer), prompt arriving after the new session opened
  (filled unless the user has typed, cleared or sent a draft there), an
  attachment that could not be restored (a warning asks the user to attach it
  again, including missing files and failed server lookups; failed downloads
  name the affected files).
- `slash-loop`: opt-in `/loop <interval> <prompt>` runs now and repeats; `/loop stop` cancels the session's shared job. Any editor can replace or stop it. Creation disabled: native input passes through, and a valid `/loop stop` still works. See [commands and tradeoffs](../docs/AUTOMATIONS.md).
- `session-mcp-status`: selecting `/mcp` in a started session replaces the slash
  suggestions with the MCP servers enabled for that session and links to harness
  Settings with the session’s host preselected. Host-native entries are limited
  to the active harness; a claude-sdk session on a host lists its Claude servers,
  only the organization-managed ones when its agent sets `skills: none` (or, with a
  status saying why, while the session-agent request is loading or after it
  fails). A host lookup failure leaves known agent entries visible. It is absent before a session starts and from side chat. When the
  server has the MCP registry on, each registry service row also shows its
  account state. States: connected; sign-in required, with an inline **Sign in**
  that runs the popup sign-in and flips the row to connected, or a **Sign in
  from Settings** link for a service that needs a typed token or workspace URL;
  unavailable, for a service the account no longer sees; signing in; failed or
  cancelled, reported on the row with Sign in available again. A host-native
  server, including one pinned by an organization's managed Claude config,
  shows connected or sign-in required when the host's sign-in manager
  reports it (via `~/.omnigent/mcp-auth-status.json`, see
  `docs/MCP_AUTH_STATUS.md`); its **Sign
  in** opens the reported URL in a new tab and the panel re-reads the host
  inventory every few seconds until the row is connected. In a claude-sdk
  session, the next turn after the row turns connected reaches that server
  without starting a new session. Custom agent servers carry no account state.
  A claude-sdk session whose agent is running also shows each host server's
  live connection in that session (connected, failed with its error, needs
  sign-in, connecting, disabled, or not loaded when the CLI omits it),
  including servers only the CLI loaded; a failed or needs-sign-in row whose
  account needs no sign-in offers **Reconnect**, which shows reconnecting,
  then the refreshed state or the reconnect error. Before the first turn the
  panel says live status appears once the agent is running. Read-only viewers
  see the state without Reconnect. A claude-native session with a live Claude
  Code pane shows each server as enabled or disabled in this session (not
  loaded when Omnigent's Settings turned it off); **Disable**/**Enable** and
  **Reconnect** type Claude Code's own `/mcp disable|enable|reconnect <name>`
  into the pane and show the result. Enable and Disable are saved for the
  session's project folder, as in Claude Code. They refuse, typing nothing,
  while a turn runs or a prompt waits, and never start a stopped pane.
  **Go to Settings** keeps the session's host
  selected even when it is a sandbox host the host picker otherwise hides.
  While the host has an enterprise `managed-mcp.json`, Claude rows are only the
  servers that file pins (no user or plugin rows), and Claude sessions reach
  Omnigent's tools only through the file's `omnigent` relay entry
  (`docs/CLAUDE_MANAGED_MCP.md`).
- `codex-plugin-skills`: typing `$` lists enabled Codex plugin skills in both
  composers, including cached plugins whose marketplace inventory is unavailable.
  Selecting a row inserts its namespaced identifier.
  When neither `codex plugin list` nor Codex's loaded-skill catalog can be read,
  the menu names the failure with Retry beside the skills it did read, instead
  of "No skills available".
- `pi-host-skills`: in both composers for Pi (`pi` and `pi-native`), typing `/`
  lists enabled Pi host skills (global, workspace, configured paths, and
  installed packages) as `/skill:<name>` when the agent's skill filter is `all`.
  Agents with `skills: none` or a named-list filter suppress Pi host
  auto-discovery and list only bundled skills. When Pi discovery is unavailable
  or a Pi settings/skill source cannot be read, the menu reports a warning with
  Retry rather than showing a complete empty catalog.
  On `pi-native`, a sent message that starts with `/skill:<name>` runs that
  skill with the rest of the message, every line of it, as its arguments. Other
  text, slash commands included, reaches Pi as typed.
- `new-command`: `/new` opens a blank new-session composer in the same project;
  working-directory selection follows the project's defaults, not the old session.
- `attachments`: attach button, paste, and drop onto the transcript; chips can
  be removed. With the CodeMirror editor, pasted files and large text also get a
  chip at the caret (see `codemirror-input`). Supported native coding agents receive binary attachments, including
  MP4, MOV, and WebM uploads up to 50 MiB, as local files.
  State: unsupported file type rejected without losing the message.
- `at-mentions`: a bare `@` in the in-session or new-session composer shows a
  "Sessions" row. Opening it (click, Enter, Tab or →) shows a "Subagents" row
  for the current session's subagents, then every other session the sidebar
  has loaded; Back or Esc goes up one level. For native coding agents and custom
  ACP agents explicitly enabled on the selected host (`workspace_file_mentions: true`
  in the agent's config; restart the host to advertise changes), workspace files and folders
  sit below the Sessions row. Typing lists the top matching sessions inline above
  the files and, after a short pause, searches session titles and the
  workspace. Picking a row puts a
  pill-styled `@name` token in the sentence; Backspace deletes a token whole, and
  deleting it untags the item. On send each token becomes a marker in place
  (`[Attached: path]` or `[Session: "title" id=… subagent=yes|no]`), and a
  tagged session adds one tool hint at the end, so native terminals show the
  markers as typed text. The sent message shows the tokens as inline pills; a
  session pill opens that session. The new-session composer lists the same
  sessions (no subagents yet) with the same title search; its files come from
  the host directory listing only, without the recursive workspace search.
  Behind `chat_composer_codemirror`, a question card's custom answer takes the
  same session tags (no files, no subagents); the answer goes to the agent with the
  markers and tool hint, and the answered card shows them as pills.
  States: file listing still loading (Enter holds; a pending session search
  does not hold it), no match (Enter sends the literal text), late results
  arriving (the highlighted row stays put), a file and a session with the same
  name (the later one gets a suffix such as `@README.md (file)`), Attach to
  agent from the file viewer (adds a token at the end).
- `context-breakdown`: the context ring in the in-session workspace bar shows
  the measured share of the window in a hover card whose "N% context used"
  headline is a link; it, or a click on the ring (Enter from the keyboard),
  opens the Context usage tray docked above the composer in the slash menu's
  slot (opening one closes the other). The tray shows "N% full" against the
  token total, a stacked bar with one theme-coloured segment per row that has a
  figure (free space is the empty track), and a legend row per category with
  its swatch and value; rows without a figure show their state ("Not measured")
  instead. Escape from the tray, ring, or composer and the "—" control close
  it and return focus to the ring; a click outside closes it. The landing page's
  ring is a plain tooltip. The
  server resolves every row against the last turn's reported usage it reads in
  the same request, and the tray only renders them: the total and Free
  space are measured; the system prompt, attachments and conversation history
  are size-based estimates; Other is the measured
  total minus those estimates (tool schemas, harness-added content, and other
  unmeasured rows) and says so when the estimates exceed the total. The system
  prompt follows how the harness receives instructions: no figure and "Not
  delivered by this harness" where it has no channel for them. Tool definitions
  list the agent's MCP servers and tool counts when its configuration is available.
  The per-file attachment
  list is folded behind a "Show N attachments" toggle. Each attachment shows its
  size and whether it was sent inline (with an estimate, or "Size only" for
  PDFs and other binary files), saved to the workspace, or not delivered (file
  removed, or a native harness could not write it to disk); a native harness
  receives each attachment it can decode as a file path. History notes how
  many earlier items a compaction summary replaced, and has no figure for a
  native harness that keeps its own history (all but Claude Code). An open
  breakdown refreshes when a turn starts, when it ends, and when the measured
  total or the context window changes. A server without the breakdown route
  still shows the measured header.
- `session-links`: the link button in the in-session workspace bar opens a menu
  containing only links the user pinned. Pin or unpin an HTTP(S) link from its
  message control, or paste an address into the menu. Bare local or IP addresses
  use HTTP; credentials are rejected. Each row opens its link and can unpin it.
  Project-file content pins open the in-app file viewer, including in embedded
  deployments, and keep comment targets. Query-based downloads keep their content URL.
  Up to eight pins are kept per session in owner-scoped browser storage, for the
  200 most recently pinned sessions. Pins are not displayed as composer chips.
- `review-context`: submitting an Agent comment in PR Changes attaches a chip
  to the session composer. Hover previews the comment, click reveals it in
  Changes, and X deletes the saved comment. Failed deletion retains the chip.
  See [local review](pull-request-conversations.md) for all four entry points.
- `dictation`: the microphone button beside the message box dictates speech
  into the composer at the caret; ⌘/Ctrl+Alt+V toggles it unless focus is in a
  terminal or code editor. While a browser or server take is listening, Enter
  keeps the dictated text and Escape discards it. The button is absent when
  neither the browser nor the server can transcribe; the desktop app's browser
  engine cannot, so there the button uses the connected server's dictation.
  Without it, the button starts macOS Dictation in the message box on a Mac,
  which then uses its own Dictation controls, and is absent elsewhere.
- `send-shortcut`: Enter or Mod+Enter, chosen in settings; only one gesture sends.
  Shift+Enter and Alt/Option+Enter insert a newline in both composers. On touch
  and narrow layouts (the mobile apps, and windows under the mobile breakpoint)
  plain Enter is a newline and an attached keyboard uses the Mod+Enter mapping
  whatever the setting: Mod+Enter sends, Mod+Shift+Enter sends with the queue,
  and Mod+Alt+Enter interrupts and sends. The Factory ticket comment box follows
  the same rule.
- `blocked-start`: hovering or focusing disabled Start explains the missing
  setup. Clicking, tapping, or trying to submit pins that explanation until
  dismissed or the missing setup is completed.
- `sandbox-profiles`: participating providers add a [profile picker](sandbox-profiles.md)
  to New session; Start waits for an authorized, current selection.
- `list-formatting`: typing `-`, `*`, `1.` or `1)` then Space at the start of a
  line indents it as a list item; the newline gesture continues the list
  (numbers increment) and ends it after an empty item.
- `focus-hotkey`: Ctrl+Shift+L focuses the in-session message box from anywhere
  in the session view (not on mobile).
- `run-in-background-hotkey`: while a Claude Code native turn runs, Ctrl+B in
  the message box (Control on macOS too) moves the running shell command or
  agent to the background and keeps the draft. It does nothing for other
  harnesses, read-only viewers, an idle turn, or servers that don't advertise
  `run_in_background`; there Ctrl+B behaves as before. In the Windows and Linux
  desktop app, Ctrl+B toggles the sidebar again once focus leaves the message
  box, for example on Interrupt (`web/src/pages/ChatPage.composer.test.tsx`,
  `web/src/hooks/useSidebarToggleHotkeys.test.tsx`).
- `cancel-sent-prompt`: Ctrl+C in the message box (Control on macOS too)
  cancels the prompt just sent. While a turn runs it stops the turn as Esc does,
  and if the composer is empty and the agent has produced no output since the
  viewer's own latest prompt, that prompt's text comes back into the composer
  for editing. A prompt still waiting in the queue is taken back out instead and
  the turn keeps running. With text selected, or a draft beside a queued prompt,
  Ctrl+C does nothing new, so copy still works. A queued prompt comes back with
  its attachments; a sent prompt with attachments, or one delivered from another
  session, stops the turn without coming back. Sending it waits until the stop
  lands. If the stop doesn't reach the agent, a restored prompt left unedited,
  with no attachment added, leaves the composer so it isn't sent twice, once its
  session is open again (`web/src/pages/ChatPage.composer.test.tsx`,
  `web/src/components/chat/cancelSentPrompt.test.ts`).
- `new-session-hotkey`: ⌘+Shift+O on macOS or Ctrl+Shift+O on Windows/Linux
  opens and focuses the new-session composer in browsers. Native shells use
  ⌘/Ctrl+N. Embedded apps require focus inside the app. Where that chord is
  Ctrl+N, an open pick list that steps on Ctrl-N keeps it. In the Windows and
  Linux desktop app the menu's New Session accelerator yields Ctrl+N while a
  pick list has focus, and takes it otherwise.
- `queue-and-steer`: messages sent while the agent is busy wait in a queue and
  can be steered into the running turn. Mod+Enter inverts Always steer for one
  message: with it on, the draft waits in the queue until the turn ends; with it
  off, the draft and the whole queue are steered. Side-chat composers queue and
  steer the same way, with their own queue strip.
  A message sent mid-turn to a native session stays at 70% opacity until the
  agent reads it. On desktop, hovering or focusing the message reveals its
  timestamp, actions, and a right-aligned note above them explaining that the
  agent will read it after its current step. The note wraps on narrow chats
  without shifting the bubble on hover. On touch, these details stay visible
  until read. Reading the message restores full opacity and removes the note.
- `interrupt-and-send`: while a turn runs, Mod+Alt+Enter (or the zap button on
  a queued message) stops the turn and sends that message first; the rest of
  the queue follows in order. This is the way to redirect harnesses, such as
  Claude Code (SDK), whose steered messages only reach the agent after the turn
  ends. A refused stop leaves the message at the head of the queue. While the
  queue is held (waiting for a host or sandbox, a rate limit or the first message's
  startup) or a stop is already pending, the message only queues and the turn
  keeps running; a failed send goes again by its Retry. With no turn running,
  Mod+Alt+Enter sends normally. Side chats do not offer it.
- `saved-send-waiting`: a message the server accepted and saved but the agent
  hasn't taken yet stays in place after the agent's turn ends, marked "Will be
  delivered when the agent is ready". It shows the same way after a reload or on
  another device, and becomes a normal message once the agent takes it. Stop
  removes it, except in native terminal sessions.
- `host-offline-hold`: a message sent to a native session whose host is offline
  waits in the queue as "Waiting for host", ahead of other queued messages, and
  sends once the host reconnects; no failed turn is recorded.
- `sandbox-start-hold`: a message sent while a managed session's sandbox is
  still starting (at create, or waking a stopped sandbox) waits in the queue as
  "Waiting for sandbox" and is sent again on its own until the sandbox is up,
  even after switching to another session.
  If the sandbox fails to launch, or is still starting after 20 minutes, the
  message stays queued with an error and a Retry; no failed turn is recorded.
- `rate-limited-send`: a message the server refuses with a rate limit (429)
  stays in the transcript as the user's own pending message, with a spinner and
  "Rate limited, retrying in N s", and sends again by itself after the server's
  wait. Messages sent after it wait behind it, in order. If the limit outlasts
  its resends (about a minute), it reads "Rate limited: not sent." with Retry.
  Remove drops it at any point. The session isn't marked as errored. The same
  holds in side chats and grid panes.
- `offline-draft`: while a session is unreachable (host offline or runner
  stranded, and not a host that reconnects on send), the message box stays
  editable and keeps its draft; only Send is disabled, and Enter, Mod+Enter and
  slash-menu commands refuse to send until the session reconnects.
- `agent-pending-draft`: while a session's agent binding is still resolving
  ("Waiting for agents…"), the message box and its reply-quote text stay
  editable and selectable; only sending waits for the agent.
- `access-lock`: a collaborator without edit access can't message the agent.
  The message box is disabled and reads "You have read-only access to this
  session" for a Viewer, or "You have comment-only access to this session" for a
  Commenter, who can still comment on the session's files. Send and Interrupt
  are unavailable, and Escape doesn't stop a running turn. A structural
  read-only reason, such as a mirrored transcript, replaces either placeholder.
- `browser-pointer-queue`: desktop Design-mode instructions (older shells) follow
  the same queue and always-steer preference, keeping their element screenshots.
  Annotate/Draw requests skip the queue: they wait in their own outbox, saved in
  the browser, send once the session is idle and its account is still the one
  signed in, and show Retry/Remove above the composer (a side chat's too).
- `pi-compact`: `/compact` follows the normal queue/Always steer preference.
  Send now interrupts the turn and compacts. During compaction, queued messages
  wait in the web queue; immediate sends are retained by the Pi integration.
- `draft-persistence`: unsent text survives arriving messages and prompts.
  New session's text and "@"-tags also survive a reload of the same tab or
  window for the same signed-in user, such as the desktop app's automatic
  refresh; attachments and picker choices do not.
- `prompt-history`: Up starts history recall only from empty text in an existing
  session. Up/Down at the text boundaries browse recalled messages; editing one
  returns to normal caret navigation. Whitespace and queued messages recalled
  for editing remain drafts.
- `edit-sent-message`: Copy to composer (arrow) on your own sent message copies
  its text and "@"-mentions into that pane's composer; attachments stay with the
  original message, which the agent already has. The transcript is unchanged.
  Sending is a new message, steered or queued like any mid-turn send, and copying
  never stops the agent. A non-empty draft asks "Replace your draft?" first.
  Side chats and writable sub-agent Workspace tabs copy into their own composer,
  where "@"-mentions return as attachment markers. A grid session pane edits its
  session's shared draft, where "@"-mentions return as tokens. The button
  is hidden on messages the server hasn't accepted yet, messages with no text,
  other contributors' messages (shared session or not), and read-only composers.
- `delivered-send-recovery`: a sent message stays out of the composer when its
  HTTP acknowledgement is lost. Delivery during draft restoration clears the
  untouched draft; user edits remain. The "Something went wrong" card from the
  failed POST clears once the delivered message appears, live or on reconnect.
  A reload while the server still holds a main-composer send (for example during
  a sandbox wake) gives its text back unless the session already has that message.
- `managed-first-input`: submitting a new managed session saves its first input
  and attachments before provisioning. Follow-ups sent during startup are saved
  in order too. They run even if the creating browser closes; reopening shows
  each message once. If the sandbox never comes up, each saved message stays in
  the transcript marked **Not delivered**, live and after reload. **Copy message
  to new session** opens New Chat with its text and attachments.
- `launch-action-required`: while a managed launch needs the user to do
  something, such as a sandbox still waiting for its owner's credentials, the session's chat
  transcript shows a yellow banner with the deployment's instructions. Provisioning
  continues, and the banner leaves when the launch moves on. Dismissing hides
  only that warning; a later one shows again.
- `palette-model-effort`: with `quick_pick_palette` on (off by default), ⌘K lists
  the open session composer's **Model** and **Reasoning Effort** (**Thinking
  Level** for Pi) under **Composer**, each showing its current value. Enter opens
  the menu's choices; picking one runs the menu's own handler. Model lists Smart
  Routing first where the composer offers it, and the whole effort row is greyed
  while Smart Routing picks the effort. A value the menu greys says why. With the
  flag off the picker mounts none of it
  (`web/src/components/composer/composerSectionSettings.test.tsx`,
  `web/src/components/composer/SessionHarnessPicker.test.tsx`).
- `palette-run-in-background`: with `quick_pick_palette` on, ⌘K lists **Run in
  background** (shown with Ctrl B) under **Conversation** under the same
  conditions as the Ctrl+B shortcut, and hides it otherwise
  (`tests/e2e_ui/chat/test_native_claude_run_in_background.py`).
- `custom-agent-placement`: New session and Add nested agent can launch an uploaded
  custom agent on a fresh sandbox with repositories when `session_bundle_workspaces`
  is advertised. Nested custom agents can also use new or existing worktrees on a
  connected host. Older servers disable the unsupported worktree combination and
  retain the registered-agent fallback on sandbox selection. Managed creates send
  the first task and attachments with the bundle when durable input is supported.
- `import-bundle`: Create custom agent → Import bundle installs a `.tar.gz` agent
  bundle and selects it. States: import in flight (Cancel and Create locked),
  rejected bundle, imported agent missing from the refreshed list, and hidden on
  a server without agent install.
- `palette-add-actions`: with `quick_pick_palette` on (off by default), ⌘K lists
  the open session composer's Add menu under **Composer**: Attach files and
  images…, Start a new side chat, Set goal… (View or update goal… once one is
  set), and Enter or Exit Plan mode. Each reads the menu item's availability
  and runs its handler, so a row the menu hides is absent and a greyed one says
  why. Only the open session's composer offers them; side chats and the
  new-session composer add none
  (`web/src/components/composer/useComposerAddPaletteCommands.test.tsx`).
- `mobile-labels`: on narrow screens labels collapse to icons without
  overlapping the stop button.
- `space-quotes`: selecting text inside a space, with the mouse, the keyboard or
  touch, offers **Reply**, **Ask in side chat** and **Add comment**; the first two
  quote the selection, with where it
  is in the space, in the session's composer or a side chat, and the third saves a
  comment on it in the space's Comments. Scrolling the space does not dismiss them;
  Escape and a collapsing selection do. New session opened from a full screen
  space keeps the space full screen; its **Create session** menu holds the
  host, permission and harness pickers in one row and starts the session there.
  While a space fills the screen beside a session, **Reply** keeps it there:
  the session's own composer opens in a popover next to the selection (a sheet
  along the bottom on a phone) with the quote added, and each later Reply moves
  it to the new selection and adds a quote card. On a desktop a drag anywhere
  on its top row (or the arrow keys, from a Move control that shows on keyboard
  focus) moves it inside the space, to read what's under it; it stays there
  when reopened, and a double-click on that row or a new Reply puts it back by
  the selection. It is the session page's
  composer shown through a portal, so draft, sending, queueing and recovery are
  the session's. Its host, permission and harness controls show in the Open
  session menu (in the sheet itself on a phone); `/permissions` and
  Ctrl+Shift+M open that menu with the picker, and so does `/model` on the
  textarea — behind `chat_composer_codemirror`, the CodeMirror input lists the
  models inline instead (see `model-argument-menu`), unless the draft carries
  reply quotes or other message context. A tall draft's quotes and
  attachments scroll within the room the popover has, so Send stays in view.
  Escape, a click elsewhere or going back into the space closes it, a `Draft ·
N quotes` badge on the Open session button (in the space's header on a
  phone) reopens it, its exit button leaves full screen with the same draft,
  and sending closes it. A parked attachment failure shows "Couldn't send a
  message · Leave full screen to retry" in it, and a "Couldn't send" badge while
  it is closed. Reply on a space's own page opens the space full screen beside
  its space session with that composer open, once the space is linked there;
  beside New session (no space session yet), Reply keeps full screen and adds
  the quote to the message the **Create session** menu shows, after any text
  the viewer already has there.

## How to get to it (user POV)

- In a Codex native chat, a Claude Code native chat, or a Polly session with a
  Goal control, send `/goal`, choose `/goal` from the slash menu, or open
  **+ → Goal**.
- In the in-session composer, a side chat, a Canvas grid cell, or the
  new-session composer, type a known command or skill such as `/help`; in a
  Claude Code or Codex native session (or with that agent chosen on the
  new-session composer), type a draft that starts with `!`.

**In-session composer** (open any session):

- Hover the model/effort pill to see the tooltip; click it to open configuration.
- Hover the host chip (status dot and machine icon) to see the host and whether
  it is connected; click it to open the host menu. The status indicator remains
  visible while connecting or without a selected host; the label describes
  those states without claiming Online or Offline.
- In configuration, open the model picker, the effort picker, or the permission
  mode menu.
- With focus in the prompt, press Shift+Tab to step the permission mode without
  opening the menu; the draft and focus stay put.
- For a custom `claude-sdk` or `codex` agent session, open configuration and
  pick an effort rung; the ladder is the harness's declared family (anthropic
  or openai) and the pick persists on the session. Changing effort after a
  completed turn applies on the next conversational turn and keeps the history.
  Claude SDK `/compact` still operates on the existing client's context.
  `/effort default` restores the harness's default. This is the in-session
  dial, distinct from the new-session composer's effort choice.
- For a `genie` session, open configuration: it offers effort only, with no
  model picker, because Genie Code CLI runs the model its own sign-in chose.
- Press Ctrl+Shift+M (Ctrl on every platform) to open the model picker without
  the gear; press Ctrl+Shift+L to focus the message box.
- In a new native session on a managed sandbox, open the model picker while it
  shows **Provisioning sandbox…**: it lists the provider's default catalog, the
  rows the new-session picker offered, until the session's host or its own
  catalog can answer. A pick is saved for the launch.
- With `chat_composer_codemirror` on, in a session with a model picker, type
  `/model ` (the command menu adds the space) or submit a bare `/model` with
  Enter or Send to list the session's models inline (see `model-argument-menu`).
- Press Ctrl+Alt+M or Ctrl+Alt+E to cycle models or effort; keep typing while
  the temporary menu shows the selected choice.
- For a Codex session, open the Terminal view and change effort there, then
  return to Chat.
- Type `/` in the message box; attach files with the button, by paste, or by
  dropping them on the transcript.
- Select `/mcp` to replace the suggestions with the MCP servers enabled for the
  session. A registry service that needs sign-in shows **Sign in**; click it
  and finish the popup, or follow **Sign in from Settings** for a token or
  workspace service. A host server that needs sign-in shows **Sign in** too,
  opening the page its host reported in a new tab. An empty list points to Settings; the command is absent
  on the new-session composer.
- For Codex plugin skills, type `$<skill-name>` in Chat and select the
  namespaced suggestion. The vendor terminal owns its own completion menu.
  A plugin catalog the host could not read is named in the Skills section with
  a Retry link.
- Click the microphone button, or press ⌘/Ctrl+Alt+V, to dictate into the
  message box. For browser or server dictation, press Enter to keep the text or
  Escape to discard it. In the desktop app the button uses the connected
  server's dictation; without it, a Mac opens macOS Dictation in the message
  box (stop it with the macOS Dictation controls), and other platforms show no
  button. A side chat's composer ("Ask a side question...") shows the same
  button under the same rule; the shortcut belongs to the main composer.
- Type `@` mid-sentence and pick a session, a subagent of this session, or (for a
  native coding agent or a custom ACP agent enabled on this host) a file or folder;
  the pick becomes a pill in the sentence. Send it, then click the session pill in the sent message to open
  that session. From the file viewer, **Attach to agent** adds a file token to
  the end of the draft.
- Send while the agent is working to queue a message, then steer it.
- While the agent is working, type a message and press ⌘⌥↵ (Ctrl+Alt+↵): the
  turn stops and the message is answered next. Or click the zap button on a
  queued message to do the same with it.
- Hover one of your sent messages and click Copy to composer (arrow) to copy
  its text into the message box, revise, and send it as a new message.
  Attachments stay on the original message.
- With the in-session message box empty, press Up to recall a previous prompt
  (or the last queued message). While writing a draft, Up stops at the top.
- With a native session's host offline, send a message; it waits in the queue
  as "Waiting for host" until the host reconnects.
- While a managed session's sandbox is still starting, send a message; it waits
  in the queue as "Waiting for sandbox" and is sent once the sandbox is up.
- With an unreachable session, type a message: the box accepts it, Send
  stays disabled, Enter shows "The session is offline. Reconnect it to send."
  and the draft remains; once reconnected, Send delivers it.
- While a session shows "Waiting for agents…", type and select text in a draft
  with reply quotes: the box accepts it, Send stays disabled, and Enter says to
  try again; once the agent resolves, Send delivers the draft.
- Type `/n`, press Tab to complete `/new`, then Enter to open the new-session
  page in the same project. Selecting **/new** in Commands also opens it.
- In a claude-sdk session, type `/cl` and click **/clear**, or type the whole
  `/clear` and press Enter; either opens a new, empty chat on the same machine.
- In a Claude Code native, claude-sdk, Codex native or codex session on a
  server with saved timers (`OMNIGENT_FEATURES=automations_v2,session_timers,session_loops`),
  type `/lo` and click **/loop**, complete `/loop 2m Say tick`, and press
  Enter: "Loop armed: every 2m" shows under the composer and `Say tick` is sent
  as a user bubble with a "Loop" label beside it; two minutes later the same
  labelled bubble appears again and the agent replies to it. Type `/loop stop`
  and press Enter to end it.
- Share the session with another editor. In that editor's composer, run
  `/loop 5m Check CI` to replace the shared job. Run `/loop stop` from
  either editor's composer to stop it.
- In a claude-sdk or Claude Code native session with a few prompts sent,
  type `/rew` and click **/rewind**, or type `/rewind` and press Enter, then
  pick a prompt (search, or **Load older prompts** in a long session). The new
  chat opens with that prompt, and its attachments, in the composer.
- With `chat_composer_codemirror` on, at a desktop width, select text in an
  agent's message and choose **Reply**: the quote becomes a card in the main
  chat's message box, with the caret on the line under it
  (`reply-quote-cards`). A side chat, and the textarea without the flag, show
  each quote as its own block with an input above it.

**Desktop browser pointer** (open a session in the desktop app):

- Choose **+ → Browser** to open a Browser soft tab and navigate to a page. Use
  Annotate to click an element and type an instruction, or Draw to mark up the
  page and add a note, then send. In a narrow pane they are under **More
  tools**; on a React page, **Parent component** in Annotate steps the pick out
  to the component around the element. Where they're unavailable (older shells),
  enable Design mode instead, click an element, type an instruction in the
  floating popup, and use Send or Enter. In a read-only sub-agent session (a
  Claude Code sub-agent, or a closed sub-agent other than a Codex side chat) the
  send is refused with "This session is read-only."
- With the `chrome_browser` feature on, the session's **Chrome browser** tab has
  the same Draw (no Annotate) over a still of its page, sent through the same
  outbox; see `chrome-browser-draw` in [the Chrome browser map](chrome-browser.md).
- Change Settings → Always steer (on by default) to choose whether
  busy-session Design-mode follow-ups queue or send immediately. Existing queued
  messages retain FIFO ordering. Annotate/Draw requests ignore it: they wait above
  the composer (Send/Enter, then Retry or Remove) until the turn ends. With
  `quick_pick_palette` on, ⌘K also lists Always steer as a setting row: type
  "always steer", press Enter, and pick On or Off
  (`web/src/shell/QuickPickCommandPalette.appCommands.test.tsx`).
- With `quick_pick_palette` on, in an open session press Cmd/Ctrl+K, type
  "model" or "reasoning effort", press Enter, then pick a value.

**New-session composer** (landing page, or New session):

- Open the full-page New session with no project: the brand logo sits above a
  time-of-day greeting. With Factory on for you and `factory_home_ideas` on
  (off by default), choose an idea card under **Build your Agent Factory**: it
  replaces the draft and focuses the composer without sending
  (`web/src/shell/NewChatDialog.linkedPrompt.test.tsx`). **Custom**, above the
  cards, enters the same mode with an empty prompt asking what the factory
  should do; it clears a card's untouched prompt but keeps typed text and tags.
  Its name, **My project**, skips one a saved project has (**My project 2**, …),
  even once the list loads late, until renamed or created. The composer is then in
  project mode: Send reads **Create project**, and a bar above the prompt names
  the project and its folder. Click the name to rename it (Enter keeps, Escape
  discards), or open the folder to choose a new folder, the current one, or
  another. Modes that skip approval (Don't ask, Bypass) are disabled with their
  reason. A selected one is swapped, in this composer only, for the harness's
  automatic-review mode (Auto on Claude, Approve for me on Codex), or its default
  where Factory offers none, and the note says so. An agent whose Lead can't
  start (Pi on a server that declares no Pi role mode, or Cursor without Ask,
  Plan or Auto-review) gets a note and a disabled Create. In a sandbox, the profile picker is hidden,
  because the project's sandboxes use the provider's default profile; ✕ brings
  it back with the composer's pick. A provider without a default, or whose
  default it no longer lists, is refused the same way. File tags
  work only when the project uses the current folder. Create makes the folder
  and project, then
  opens its Lead with the prompt and tags. A failed create keeps the prompt and
  offers **Try again**; once the project is saved, its settings, card and ✕ stay
  locked until the retry. If Factory turns off for you mid-create, the saved
  project's notice and locks stay, and Try again returns once Factory is back
  on. ✕ leaves project mode, keeps the prompt and restores the replaced mode,
  as does Factory or `factory_home_ideas` turning off before Create
  (`starter card project mode` in `web/src/shell/NewChatDialog.test.tsx`).
- **Add nested agent** opens this composer scoped to the source session, with
  that session's sandbox preselected. See [sibling entry points](sessions.md#how-to-get-to-it-user-pov).
  If creation is rejected, the same composer restores the prompt and attachments.
- Select **Codex → + → Plan** and confirm the **Plan mode** badge before sending.
- Write a prompt or attach a file before choosing a working directory. Hover
  or focus disabled Start to see what is missing; click, tap, or press Enter to
  keep the tooltip open. Click elsewhere or press Escape to dismiss it. Choose
  a directory to clear the tooltip and enable Start.
- Open `/?prompt=Explain%20this%20code`. Check that the
  draft is filled and editable, no session starts until Send, and an embedded
  deployment stays under its mount path. Browser proof:
  `tests/browser_ui/chat/test_prompt_url.py`; router and draft edge cases:
  `web/src/shell/NewChatDialog.test.tsx` (`prompt URL handoff`).
- Type a prompt in New session, inside a project or not, and reload without
  sending. The text and its "@"-tags come back. Browser proof:
  `tests/browser_ui/chat/test_prompt_url.py::test_unsent_new_session_prompt_survives_page_reload`;
  reload edge cases: `web/src/shell/NewChatDialog.linkedPrompt.test.tsx`.
- From the Inbox, expand an Omni Advisor suggestion and click one of its action
  buttons. The New Chat composer opens with the action's prompt as an editable
  draft, through the same one-time handoff token; nothing is sent until Send.
  Component proof: `web/src/pages/InboxPage.test.tsx` (`takes an agent action
and opens the composer with its prompt`).

- On a deployment whose launches can report that the user needs to act, start a
  managed session whose launch needs you, e.g. a sandbox still waiting for its
  owner's credentials. The session's chat
  transcript keeps showing **Provisioning sandbox…** and adds a yellow banner
  saying what to do. The terminal view doesn't show it.
- Open the host chip, expand **Offline hosts (N)**, then **Show more**. Check the
  same menu on mobile and with a managed sandbox available. Offline rows remain
  disabled; a remembered offline selection still requires an explicit switch.
- With the browser app focused, press ⌘+Shift+O (macOS) or
  Ctrl+Shift+O (Windows/Linux) to open and focus a clean new-session
  composer.
- Hover the model/effort pill to see the tooltip.
- Hover the host chip to see the selected host or sandbox and its connection.
- Pick a harness, then open its configuration for model, effort (Codex, Claude,
  Pi, Devin), and permission mode before the session exists. Ctrl+Shift+M also
  opens the agent/model picker here. Genie is under **Other…** and shows no
  model list; like the other Agent SDK harnesses, it has no effort choice here.
- Press Ctrl+Alt+M or Ctrl+Alt+E to cycle models or effort before launch.
  The menu previews the choice briefly while focus stays in the message box.
- With a managed sandbox selected and no connected host, the model picker lists
  the sandbox's default catalog when `/v1/info` advertises `default_models` (an
  unbound gateway with `sandbox.model_discovery`, or a provider hook): rows under
  the provider's label plus a "Default" row, for native and SDK agents.
  A failed listing shows its error and keeps Default launchable; a
  harness the catalog cannot serve keeps its ordinary list. When the provider
  reports `unsupported` (no model can serve the harness), the composer shows
  its reason and submit stays disabled; opening the picker (including by
  Ctrl+Shift+M) or its "Other..." harness submenu prefetches the shown harness
  rows' previews, and a harness row
  whose preview is `unsupported` renders disabled with that reason. Agent rows
  (bundle and your own) are never grayed out, since they can switch brains or
  bring their own provider; selecting one with no models still blocks submit,
  and a blocked brain harness is named in the message. A failed or timed-out
  preview never disables anything. This is distinct from a connected host's
  own catalog and from a bound (`inference_models`) target. Covered by
  `tests/e2e_ui/start_session/test_sandbox_gateway_models_without_binding.py`,
  `tests/e2e_ui/start_session/test_sandbox_model_selection.py::test_optional_gateway_preview_without_a_host`
  and `tests/e2e_ui/start_session/test_sandbox_model_selection.py::test_sandbox_harness_without_reachable_models_blocks_launch`.
  With no sandbox catalog for the harness (no model capability, or discovery
  reports it `unconfigured`), Codex, Devin and Pi offer one "Default" row that
  launches the harness's own default, while Claude Code lists its built-in
  models.
- Open a project's actions menu in the sidebar → **Project settings**, pick
  Claude Code, Codex, or Pi as the agent, then set **Model** and **Effort**.
  Click **New session in project** and check the pill shows both.
- As the project owner with Factory and beta storage enabled, open **Connections
  → Slack → Open** to page through links with **Show more**, **Link channel** or
  **Disconnect**. Confirm
  changes save immediately and a channel-claim conflict preserves every field.
- Attach files or type `/` before the first send.
- For a managed sandbox, submit a prompt and close the browser once the session
  URL appears, while provisioning is still in progress. Reopen that URL after
  startup and check that the first turn completed without another send. Repeat
  with an attachment and with the original tab left open.
- While the managed session is still starting, send two more messages from the
  in-session composer, then close the browser. Reopen after startup and check
  that all three reached the agent in order. Ordinary busy-session queueing
  resumes after the first input is delivered.
- For a managed sandbox that fails to start (e.g. an Arclet whose host never
  comes online), send a prompt with an attachment and wait for the failure. Check
  the prompt stays marked **Not delivered**, also after reload. **Copy message to
  new session** opens New Chat with the text and attachment.
- Select a Codex host and workspace, then type `$<skill-name>` and select the
  namespaced plugin suggestion before starting the session; an unreadable
  plugin catalog shows the same warning and Retry here.
- With an Arca connected, choose **Arclet Sandbox** with a native terminal agent
  and type `/` for Claude or `$` for Codex before the first send. The menu previews that Arca's home-level
  catalog; selecting a skill completes the prompt while the launch stays on Arclet.
  Skill roots or plugins installed only on the connected host may be missing on
  the sandbox. With no connected Arca, host skills become available after the sandbox starts.
  SDK agents continue using their bundled skills before the sandbox starts.
  Browser coverage: `tests/browser_ui/chat/test_arclet_skills.py`.
- Open **MCPs** in the workspace bar above the composer (the plug icon when space is tight), then turn
  services on or off in **Tools for this session** before launching on a host or
  sandbox. Turning a service off keeps its account connected. Explicit selections
  are remembered for new sessions in this browser; an unsent draft takes precedence.
  Reload to verify both remembered selections and choosing none.
  If the catalog fails, retry or turn off saved services by ID to launch without
  MCPs. The error itself leaves preferences intact.
- Turn on an unconnected OAuth service to open its sign-in popup. Complete sign-in
  to select it; for Databricks, first enter the workspace URL and choose
  **Connect workspace**. Bearer-token services require **Manage MCP accounts**
  before selection. Use **Reconnect** if a selected service loses its connection.
- Dictate with the microphone button or ⌘/Ctrl+Alt+V before the first send,
  under the same desktop rule as above.
- Open the agent picker's custom agents, then Create custom agent → Import
  bundle: pick a `.tar.gz` agent bundle. It installs, closes the dialog, and
  selects the agent, which stays listed after a reload. A rejected bundle (for
  example a server agent's name) keeps the dialog open with the server's reason.
  Under picker curation (`restrict_to_agent_names`, see
  `native-harnesses.md`) this New Chat entry point is absent: a curated
  deployment offers no bundle import from New Chat.

- With `quick_pick_palette` on, open a session, press Cmd/Ctrl+K and type
  "attach", "side chat", "goal" or "plan mode", then press Enter to run the
  Add menu's action. A row that can't run stays listed with the reason.

**Context breakdown** (open a session with at least one finished turn): hover
the context ring at the right end of the workspace bar above the composer for
the measured summary, then click its headline or the ring to open the Context
usage tray above the composer.

**Session links** (open any session at desktop width): pin a chat message link
with its pin control, or paste an address into the link menu above the composer.
Open or unpin a saved link from that menu, or unpin it in the message.

**Fork dialog** (Fork in the session header menu, or Fork from here on a
message, with a native target): the same model, effort, and permission mode
pickers, seeded from the source session when its harness family is kept.

**Mobile** (either composer on a phone-sized viewport): host and harness/model
controls live in the top-right glass group. The composer starts as one row with
Add, hint text, microphone, and Send; focusing the textarea expands it into a
stacked layout with permission controls. Add alone does not expand it. On the
landing page, choose the working directory below the headline; in a session,
find the current directory in the session-actions menu. Running background
tasks remain accessible from the session header.

**Side chat** (from an existing session you own): choose **+ → Start a new side
chat** in the composer, **Workspace → + → Side chat**, or **Ask in side chat** on
selected text. Editors and viewers of a shared session don't get these. For native Codex, send the first message before using its model/effort
pill; later selections apply on the next turn. For other supported harnesses,
open the side-chat model pill to choose model/effort before or after its
first message. Follow the **Side-chat settings** recipe in [Sessions](sessions.md)
for draft persistence and parent-isolation checks. The microphone beside
**Ask a side question...** starts dictation. Copy to composer (arrow) on a sent
side-chat message loads it into that side chat's composer, not the main one.

**Grid cell** (desktop session grids, see [Sessions](sessions.md)): each cell's
one-row composer shares its session's draft with the full-screen composer, sends
its tags and review comments as the full-screen composer does, and shows the
review comments as chips. When a Lead's newest reply ends on a question, the cell
shows the question tray with the suggested answer and **Use this**, which sends it,
while the reply's card is a stub. The cell isn't pre-filled with it, since its draft
is the session's (`web/src/components/chat/SideChatPane.test.tsx`). Sending while the session works queues the message on
that session, as the full-screen composer does: it waits in the cell's queue strip
(edit, steer, remove) and sends when the turn ends. With Always steer on it steers
into the running turn instead, and Mod+Enter queues it; with it off, Mod+Enter
steers the whole queue. Editing a
queued message brings its tags back as tokens. The queue belongs to the session, so
the full-screen view shows and flushes the same messages; a reload drops a cell's
queued messages, where the full-screen composer restores its own. Escape does not
stop a cell's turn, and Interrupt shows only while the draft is empty, so a draft
sends. Typing "@" opens the full-screen "@" picker over that session: its sessions,
and its workspace files when the harness opens them. A picked tag is kept in the
shared draft, so it carries to the full-screen view, and is sent as its marker.
Enter picks from the open picker and never sends while it is open, and Mod+Enter
waits for it too. Tags are picked only in the cell's main text, not in quote cards,
and show as plain `@name` text, not as pills. It also shows the session's host,
permission mode (switchable by the owner), and the same model and effort picker as
the full-screen composer, which changes only that session (Smart Routing too, where
eligible). Shift+Tab in the cell's composer steps that session's mode too, even with
the "@" picker open; side chats and subagent tabs keep Shift+Tab for focus.
Switch the host from the cell's host menu when you can edit the session. The model picker
is hidden along with the composer for a viewer who can't edit the session. It is
inert while the session is unreachable or structurally read-only, such as a Claude
Code sub-agent. A cell whose managed sandbox is still launching lists no models until
its host is bound, unlike the full-screen composer, which previews the sandbox's
catalog.

- In a space filling the screen beside a session, select text and choose
  **Reply**: the session's composer opens next to the selection. On a phone it is
  a sheet along the bottom.

## Driving it with the repro environment

Preconditions: a running instance (`verify-env start`, then `verify-env
doctor`), the built web UI, and mock replies configured for any journey that
sends a message. Run e2e tests through the instance:

```sh
verify-env run -- python -m pytest <test> --ui-skip-build --video=on \
  --output="$VERIFY_EVIDENCE/composer"
```

Tests under `tests/browser_ui/` stub every backend call and need no instance:
`uv run pytest <test> --browser-ui-skip-build --video=on --output="$VERIFY_EVIDENCE/composer"`.

For managed MCP journeys, the server must have an administrator-configured
registry enabled and a service visible to the current account; otherwise the
picker is hidden or the catalog is empty. Host and sandbox runners must support
managed MCP services. Use a fictional local OAuth provider for live sign-in
checks and allow popups; the browser tests below stub the catalog and callbacks.
Other connection providers alone do not enable the managed MCP picker.

For the inline `/model` list, turn `chat_composer_codemirror` on in ⌘K and open
a session with a model catalog; component coverage lives in
`web/src/pages/ChatPage.composer.test.tsx` under "Composer /model list in the
CodeMirror editor" (list, filtering, Enter/Tab/Esc, the bare-`/model`
intercept, and the blocked-submit gates).

- **`touch-targets`, new-session and in-session composers:**
  `tests/browser_ui/chat/test_composer_geometry_contract.py::test_landing_and_live_cards_share_the_geometry_contract`
  uses the built SPA with mocked APIs (no server required), comparing touch and
  mouse input at phone, tablet, and desktop widths.

- **`prompt-link`, Inbox action handoff:** with an Omni Advisor suggestion in
  the Inbox, expand it and click an action. The New Chat composer should open
  with the action's prompt filled in and editable, the handoff token gone from
  the URL, and no session created until Send. Component coverage:
  `web/src/pages/InboxPage.test.tsx` (`takes an agent action and opens the
composer with its prompt`).

- **`context-breakdown`:** in a session with a finished turn and an attached
  image or text file, click the context ring (or the hover card's headline).
  Check that the tray docks above the composer like the "/" menu, that its
  summary matches the hover card, that the bar's segments match the legend's
  swatches, that estimates carry "~", and that the attachment rows name the
  files with their sizes. Typing "/" swaps the tray for the slash menu; Escape
  and "—" close it back to the ring. Cross-check the rows with
  `measured` and `categories` from `GET /v1/sessions/<id>/context-breakdown`;
  on a harness without an instruction channel (e.g. Cursor's terminal agent)
  the System prompt row reads "Not delivered by this harness". Component coverage:
  `web/src/components/composer/ComposerContextBreakdown.test.tsx`,
  `web/src/components/composer/ComposerContextTray.test.tsx` and
  `web/src/components/composer/ComposerContextRing.test.tsx`; slot sharing with
  the slash menu: `web/src/pages/ChatPage.composer.test.tsx`; server
  rows: `tests/server/test_context_breakdown.py`; instruction delivery:
  `tests/runtime/test_prompt.py`; read access and measured total:
  `tests/server/integration/test_sessions_permissions.py::test_context_breakdown_requires_read_access`.

- **`session-links`:** pin an agent's local link from its message; open it from
  the menu and reload to check persistence. Pin a typed address and unpin its
  row, then unpin a message link from the message and verify the menu is empty.
  E2E: `tests/e2e_ui/composer/test_session_links.py`; components:
  `web/src/components/composer/ComposerSessionLinks.test.tsx` and
  `web/src/components/blocks/ChatMarkdown.pinnedLinks.test.tsx`; storage:
  `web/src/lib/pinnedSessionLinks.test.ts`.

- **`blocked-start`:** on a fresh new-session page with no working directory,
  enter a prompt or attach a file. Hover disabled Start, click it, then move
  away: its tooltip should stay visible. Check dismissal by outside click,
  Escape, or tabbing away from focused Start, plus Tab focus and Enter submission;
  no session should be created.
  Choose a working directory and check that the tooltip disappears and Start
  enables. Repeat with a phone viewport and touch input. Component coverage:
  `web/src/shell/NewChatDialog.test.tsx`.
- **`offline-hosts`:**
  `tests/e2e_ui/start_session/test_start_session.py::test_start_session_keeps_offline_host_selected`
  covers the connected-host and managed-sandbox variants with stubbed host responses.
  Repeat at a phone viewport; desktop reconnect exceptions also have component
  coverage in `web/src/shell/NewChatDialog.test.tsx`.
- **`pill-tooltip`, `pill-tooltip-suppressed`, in-session:**
  `tests/browser_ui/chat/test_composer_tooltips.py::test_pill_uses_one_tooltip_and_suppresses_it_while_picker_is_open`
  (runs with zero and one turn).
- **`pill-tooltip`, new-session composer:** no browser-level coverage; the web
  unit tests for the new-session dialog cover it. Manually: open the landing
  page, hover the pill, and expect the same styled rows as in a session, not a
  plain browser title tooltip.
- **`host-tooltip`, in-session:**
  `tests/browser_ui/chat/test_composer_tooltips.py::test_host_chip_tooltip_names_the_host_and_matches_the_pill`
  (connected, menu suppression, same surface as the pill); disconnected and
  asleep in `tests/e2e_ui/sessions/test_host_badge.py`; a provisioning sandbox
  handing over to its connected host in
  `tests/e2e_ui/start_session/test_managed_first_message_routing.py::test_managed_first_message_rebinds_live_stream_across_replicas`.
- **`host-tooltip`, new-session composer:** no browser-level coverage; the web
  unit tests for the new-session dialog cover it. Manually: open the landing
  page, hover the host chip, and expect the same card as the pill's tooltip
  with the host and its status, not a plain browser title tooltip.
- **`pill-opens-config`:**
  `tests/e2e_ui/chat/test_composer_pill_hover_matches_hit_area.py::test_composer_pill_highlighted_label_is_clickable`
- **`model-picker`, in-session:**
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_picker_lists_only_live_databricks_models`,
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_picker_updates_after_delayed_catalog`,
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_picker_highlights_the_reported_model`,
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_alias_selection_persists`.
  These cases patch browser session/catalog responses; they do not drive a
  native model change.
  A launching sandbox's provider catalog (Claude, Codex, and Pi) and its
  replacement by the host's or the session's own catalog:
  `tests/browser_ui/chat/test_model_catalog.py::test_launching_sandbox_offers_its_provider_catalog`,
  `tests/browser_ui/chat/test_model_catalog.py::test_bound_host_catalog_replaces_the_launch_preview`,
  `tests/browser_ui/chat/test_model_catalog.py::test_session_catalog_replaces_the_launch_preview`
- **`model-picker`, in-session with a real Claude terminal (nightly):**
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_picker_repeated_pins_reach_the_real_terminal`
  selects pinned Opus through the gear, repeats it through the model pill,
  then returns to Sonnet through Ctrl+Shift+M. Each uses the real browser,
  server, owned isolated host, runner and Claude CLI. Subsequent mock requests
  retain the wire model's exact generation; native status and `requestedModel`
  retain the selected `[1m]` suffix, and the correlated API request includes
  the `context-1m` beta. Chat and the persisted transcript each contain the
  reply once, with no model-change error. Requires Claude Code and tmux. Use
  a clean container when machine-managed Claude settings override the mock
  endpoint; this does not establish live gateway compatibility.
- **`model-picker`, paused Pi after server restart (own environment):**
  Start a Pi session on a host with a configured local catalog, pause the
  session, restart only the server, and reload the session. Open the model
  picker through the gear, model pill, and Ctrl+Shift+M; the host models must
  appear while the runner remains offline. Repeat for a sub-agent that inherits
  its host from an ancestor. The component scenario
  `tests/server/routes/test_sessions_snapshot.py::test_session_snapshot_fills_cold_pi_catalog_from_host`
  covers direct and inherited hosts, concurrent reads and refresh publication.
  Direct-host browser evidence is in the PR Demo; inherited-host browser and
  live-provider resume checks remain manual gaps.
- **`model-picker`, row hover (both composers):** no browser-level coverage;
  `web/src/lib/composerModelLabel.test.ts`. Manually: hover a row labeled with
  a family name and expect its full model ID; the Fusion row shows none.
- **`model-picker`, long mixed catalog:** in session,
  `tests/browser_ui/chat/test_model_catalog.py::test_long_catalog_groups_by_creator_and_searches_by_keyboard`
  opens on the selected creator, keeps the height cap and search while
  scrolling, and picks a model in a collapsed group by keyboard. Creator
  attribution is in `web/src/lib/modelCreators.test.ts`; grouping, search,
  and keyboard cases for every composer are in
  `web/src/components/composer/ComposerConfigSections.test.tsx`. The mock
  environment has no long multi-creator catalog, so check the new-session
  composer and side chat manually: pick Pi on a host whose Pi lists models
  from several labs, open its configuration, expand a creator, search for
  another creator's model, and pick it.
- **`model-picker`, new-session composer:**
  `tests/e2e_ui/start_session/test_model_flows_prelaunch.py::test_claude_default_entry_names_the_true_default`,
  `tests/e2e_ui/start_session/test_native_picker_cli_parity.py::test_codex_picker_offers_the_clis_catalog_and_default`
  (real host and Codex CLI; custom, bundled, and hidden defaults on desktop and mobile),
  `tests/e2e_ui/start_session/test_codex_catalog_availability.py::test_codex_prelaunch_label_reflects_catalog_availability`
  (desktop and mobile; populated catalogs without a default, empty catalogs, and probe failures),
  `tests/e2e_ui/start_session/test_cursor_native_prelaunch_picker.py::test_new_chat_offers_the_hosts_cursor_models_before_launch`
  (real host with a signed-in `cursor-agent` double: choosing Cursor on a selected host offers
  Edit → Models from that host's `cursor-agent models` before the first message),
  the Cursor cases in `web/src/shell/NewChatDialog.test.tsx` (the pick rides the create as
  `model_override` next to the mode's launch args; a failed host lookup shows its reason and sends
  no override),
  `web/src/shell/ProjectSettingsDialog.test.tsx` (Cursor cases: a project's sidebar menu →
  Project settings → Default agent → Model offers the same host-resolved catalog for a
  model-picker harness; with no catalog the field stays visible but disabled with an explanatory
  hint, and Save stores no default),
  `tests/e2e_ui/start_session/test_composer_transition.py::test_selected_model_survives_delayed_create`
- **`effort-picker`, new-session composer:**
  `tests/e2e_ui/start_session/test_codex_effort_prelaunch.py::test_new_codex_session_gear_offers_reasoning_effort`
- **`project-session-defaults`:**
  `tests/e2e_ui/sessions/test_project_settings_model_default.py::test_project_effort_default_seeds_new_session`
  (real host and Claude CLI against the mock model),
  `tests/e2e_ui/sessions/test_project_settings_model_default.py::test_project_settings_model_and_effort_defaults_round_trip`;
  ladder and precedence cases in `web/src/shell/ProjectSettingsDialog.test.tsx`
  and `web/src/shell/NewChatDialog.projectPrefill.test.tsx`.
- **`project-factory-slack-links`:**
  `web/src/projectHome/FactorySmokeJourneys.test.tsx` covers the main **Link channel**/**Disconnect**
  flow and the project Factory opt-in boundary. The server authorization and
  uniqueness contract is covered by `tests/server/test_factory_beta_slack_link.py`.
- **`effort-picker`, SDK in-session composer:**
  `tests/e2e_ui/chat/test_sdk_effort_dial.py::test_claude_sdk_session_offers_the_effort_dial`
  covers selection, persistence and reload. The stale-catalog cases in
  `web/src/store/chatStore.navigation.test.ts` cover saving while catalog refresh stalls.
  The effort-transition cases in `tests/inner/test_claude_sdk_executor.py` and
  `tests/inner/test_codex_executor.py` cover subsequent turns and default reset.
  Manually, complete a turn, change effort, then send a follow-up; inspect the
  mock provider request to confirm the new effort and prior conversation.
- **`model-picker`, `effort-picker`, refused change:** the rollback cases in
  `web/src/store/chatStore.test.ts` and the composer case in
  `web/src/pages/ChatPage.composer.test.tsx` (`pnpm --dir web test`). A pick
  during Codex startup waits for the terminal, then applies. If startup does
  not become ready within the recovery budget, the pill keeps the previous
  selection; server/runner coverage is in
  `tests/server/integration/test_codex_model_change_after_idle_reap.py`.
  Real Claude refusal coverage (nightly):
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_refusal_preserves_a_newer_same_model_selection`
  pauses only its owned CLI while a browser model change is pending, then
  repeats that selection in a newer silent API write with a different effort.
  The real request returns 503 and an actionable error card; the pending
  indicator clears, the reported model stays unchanged, and the newer saved
  model/effort survive. Cleanup kills the paused CLI, so this case does not
  prove a retry after refusal.
- **`effort-terminal-mirror`:**
  `tests/e2e_ui/chat/test_codex_effort_terminal_composer_mirror.py::test_codex_terminal_effort_change_reaches_composer`,
  `tests/e2e_ui/chat/test_codex_effort_terminal_composer_mirror.py::test_composer_effort_pick_survives_terminal_turns`
- **`permission-mode`:**
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_permission_mode_switch_persists`
- **`permission-mode-hotkey`:** in session with a real Claude CLI,
  `tests/e2e_ui/chat/test_claude_native_permission_switch_from_dont_ask.py::test_shift_tab_cycles_permission_mode_from_composer`.
  The E2E is nightly; Codex and Devin have component tests but no dedicated
  shortcut E2E in the suite.
  Component tests cover the in-flight, refused, downgraded, next-lap, menu-reset,
  Codex/Devin full cycles, slash-menu, viewer, read-only
  and unreachable states in `web/src/pages/ChatPage.composer.test.tsx`, mention-menu
  priority in `web/src/pages/ChatPage.mention.test.tsx`; mode ordering and
  wraparound are in
  `web/src/lib/permissionModeCycle.test.ts`.
  `web/src/shell/NewChatDialog.test.tsx` checks that Shift+Tab on the landing
  page leaves the launch mode unchanged and does not prevent focus traversal.
- **`permissions-command`:** with a real Codex CLI (nightly),
  `tests/e2e_ui/chat/test_codex_native_permissions_command.py::test_permissions_command_opens_codex_approval_picker`.
  `tests/browser_ui/chat/test_slash_menu.py::test_permissions_command_opens_the_codex_approval_picker`
  checks that the menu closes after a pick. Gating, the owner check, arguments,
  and the plain-text fallback on Claude Code, Devin, and claude-sdk are in
  `web/src/pages/ChatPage.composer.test.tsx`.
- **`plan-mode`:** with a real Codex CLI and a mock model, creation in Plan mode
  and subsequent composer toggles preserve the preset and agent instructions in
  `tests/e2e_ui/chat/test_codex_plan_mode_instructions.py::test_codex_plan_mode_creation_and_toggles_preserve_instructions`.
  Landing-page arming is in `web/src/shell/NewChatDialog.test.tsx`; the older-host
  refusal is in `tests/server/integration/test_multipart_create_host_launch.py`.
- **`model-picker`, `effort-picker`, `permission-mode`, Fork dialog:** the
  permission-mode picker has component coverage in
  `web/src/shell/ForkSessionDialog.test.tsx`; drive the model and effort
  pickers by hand: fork a Codex session, pick another effort in the dialog, and
  expect the new session's pill to show it. See [sessions](./sessions.md).
- **`managed-mcp-picker`, new-session composer:**
  `tests/e2e_ui/sessions/test_mcp_registry_connections.py::test_managed_mcp_selection_is_sent_with_launch`
  covers desktop sandbox and mobile local-host launches, including a long catalog
  in a short viewport with a reachable last row and visible heading and footer.
  After launch, the same cases use desktop agent info and mobile **Agent info** to select managed
  services on a builtin agent and remove unavailable references after registry
  disablement, while custom MCP controls remain read-only. The module has four
  browser cases: these two launches, settings sign-in routing, and the
  Databricks sign-in launch below. Selection persistence,
  explicit opt-out during a persistent catalog failure, launch gating during
  sign-in, and an absent picker without registry enablement
  are covered in `web/src/shell/NewChatDialog.flow.test.tsx`.
- **`managed-mcp-sign-in`, new-session composer:**
  `tests/e2e_ui/sessions/test_mcp_registry_connections.py::test_databricks_connects_from_launch_picker`
  covers the workspace prompt and successful sign-in before a desktop host
  launch. `web/src/components/McpRegistry.test.tsx` and
  `web/src/lib/mcpRegistry.test.ts` cover selection after sign-in, cancellation,
  retry, reconnect, and closed or blocked popups (`pnpm --dir web test`).
  `tests/server/integration/test_mcp_gateway_http.py::test_real_http_oauth_refresh_through_gateway`
  covers real OAuth, refresh, account reuse, and disconnect without a browser
  or external credentials (`uv run --no-sync pytest tests/server/integration/test_mcp_gateway_http.py`).
  Manually on desktop and mobile: select an unconnected OAuth service, confirm
  launch is disabled while sign-in is pending, then approve in the popup and
  expect it to close with the service checked and the selection count updated.
  Repeat with popup cancellation: expect an error, an unchecked service, and a
  usable retry. Launch on a host and a sandbox with the selected service and
  confirm its tools are available on the first turn.
- **`new-command`:**
  `tests/browser_ui/chat/test_slash_menu.py::test_new_command_opens_landing_in_current_project`
  covers Enter, Tab then Enter, and clicking the command, with first-class,
  off-sidebar, partial-sidebar, and no-project sessions.
  `tests/browser_ui/chat/test_slash_menu.py::test_new_command_respects_unfiled_sidebar_row`
  covers explicit removal from a project;
  `tests/browser_ui/chat/test_slash_menu.py::test_new_command_project_lookup_error_is_visible_and_retryable`
  covers failed lookup and retry without using a stale project name.
  `tests/browser_ui/chat/test_slash_menu.py::test_new_command_deleted_project_opens_unfiled`
  covers deleted projects with dangling session membership.
  No running agent is needed.
- **`slash-menu` (claude-sdk `/clear`) and `slash-rewind`:** the browser
  scenarios select the command from the menu against a real Claude CLI on the
  mock LLM:
  `tests/e2e_ui/chat/test_claude_sdk_clear.py::test_claude_sdk_clear_follows_a_new_empty_session`
  and
  `tests/e2e_ui/chat/test_claude_sdk_rewind.py::test_claude_sdk_rewind_follows_the_truncated_session`.
  At the process boundary, with a real Claude login, Claude Code native
  `/rewind` is covered by
  `tests/e2e/test_host_claude_native_fork_e2e.py::test_rewind_claude_native_resumes_only_the_earlier_history`
  (opt in with `OMNIGENT_E2E_CLAUDE_NATIVE=1`) and claude-sdk `/rewind` by
  `tests/e2e/test_host_claude_sdk_e2e.py::test_rewind_claude_sdk_keeps_only_the_earlier_turns`
  (opt in with `OMNIGENT_E2E_CLAUDE_SDK=1`). The typed
  full command, the fallback to text or a custom command, and a prompt that
  arrives after the redirect are component-covered in
  `web/src/pages/ChatPage.composer.test.tsx`; the picker's older-prompt
  loading, retry and stale replies in `web/src/components/RewindPicker.test.tsx`.
  Manually, repeat both entry routes (menu click; whole command plus Enter)
  for SDK `/clear`, SDK `/rewind` and native `/rewind`, and rewind to a prompt
  with an attachment. Each `/clear` moves the view to an empty chat on the
  same machine, and the original chat ends with a notice linking to it. The
  capability gate is also in `web/src/pages/ChatPage.composer.test.tsx`.
- **`slash-menu`:**
  `tests/browser_ui/chat/test_slash_menu.py::test_slash_menu_tracks_real_focus_and_wrapping_keyboard_navigation`,
  `tests/browser_ui/chat/test_slash_menu.py::test_slash_menu_shows_full_skill_description`,
  `tests/browser_ui/chat/test_slash_menu.py::test_slash_menu_shows_a_long_single_match_from_the_keyboard`,
  `tests/browser_ui/chat/test_slash_menu.py::test_slash_menu_highlight_opens_no_tooltip_in_the_mobile_layout`,
  `tests/browser_ui/chat/test_slash_menu.py::test_slash_menu_bounds_a_very_long_skill_description`,
  `tests/e2e_ui/chat/test_side_chat_slash_command.py::test_side_chat_slash_menu_and_skill_invocation`;
  incomplete catalog:
  `tests/e2e_ui/chat/test_codex_skills_menu_inventory_failure.py::test_failed_plugin_inventory_is_not_shown_as_an_empty_catalog`.
  claude-sdk `/clear` is in the `/clear` and `slash-rewind` recipe above.
- **`command-and-shell-tint`:** component coverage, run with vitest from
  `web/`: `web/src/components/composer/composerHighlight.test.ts`
  (classification, including the harness-specific `!` rules),
  `web/src/pages/ChatPage.composer.test.tsx` (`Composer native shell mode` and
  the CodeMirror release-flag cases),
  `web/src/components/chat/SideChatPane.test.tsx`,
  `web/src/shell/NewChatDialog.test.tsx` and
  `web/src/pages/ChatPage.userBubble.test.tsx` (sent-bubble tint). Manually,
  in a Codex native session as owner, type `!echo hi`: the `!` is tinted and
  the hint shows; add an @-tag and send to see the refusal. Repeat in a side
  chat, a Canvas grid cell and on the new-session composer, with and without
  `chat_composer_codemirror`.
- **`goal-command`:**
  `tests/e2e_ui/chat/test_codex_goal_mode.py::test_codex_goal_mode_processes_first_message_with_untrusted_hooks`
  drives a real Codex native session through **+ → Goal**, bare `/goal`, and
  the slash-menu row. Component coverage in `web/src/pages/ChatPage.composer.test.tsx`
  also checks Polly's command-backed dialog, full objective forwarding, and
  same-named skills when Goal is unavailable. New-session and side-chat
  composers do not expose this session Goal dialog.
  `web/src/components/goal/useGoalState.test.tsx` covers external goal changes,
  session switches, and polling races; `GoalDialog.test.tsx` in that directory
  covers preserving drafts during background updates. Manually, in a started
  Codex native Chat, send `/goal <objective>` while idle and during work. The
  goal indicator should appear within a few seconds without reopening controls.
  Open Goal, change the objective, budget, and mode, and wait ten seconds:
  the unsaved edits should remain. Pause or resume the goal and confirm the
  indicator follows its status; then delete the test goal. During a temporary
  goal-read failure, the indicator should remain. Restore connectivity and
  return to the tab to confirm it refreshes without reopening Goal.
  If goal setup times out or loses its reply, the goal may already have been
  saved even though the objective message was not delivered. Inspect Goal
  before resending: another `/goal <objective>` sets that objective again.
- **`session-mcp-status`, in-session composer:** component coverage lives in
  `web/src/pages/ChatPage.composer.test.tsx`. Manually open a started session,
  select `/mcp`, and expect the effective MCP names and descriptions under
  **Enabled for this session**. Repeat with no MCPs and expect the empty state
  and Settings link; confirm `/mcp` is absent on the landing page and side chat.
  Native host entries must match the active harness; a host error is shown
  without hiding MCPs declared by the bound session agent. While the host loads,
  its loading status stays visible alongside agent entries; a session without a
  known host shows unavailable status rather than an empty inventory (a claude-sdk session
  without a host lists only its agent's servers). In a
  claude-sdk session on a host with Claude MCP servers, expect them listed, and
  only the managed ones when the agent sets `skills: none`. Click
  **Go to Settings** and confirm the session’s harness and host are selected
  (Claude’s page for a claude-sdk session). For the post-sign-in journey, start
  a claude-sdk session while a Claude server needs sign-in, finish the sign-in
  outside Omnigent, then send another message and expect the agent to use that
  server's tool. Covered by
  `tests/e2e_ui/chat/test_claude_sdk_host_mcp_servers.py::test_claude_sdk_session_reaches_mcp_server_signed_in_mid_session`
  and, for a reconnect that hangs, `tests/e2e/test_claude_sdk_mcp_reconnect_timeout_e2e.py`.
  For live state, open `/mcp` in a new claude-sdk session on a host and expect
  the not-running note; send a message while a Claude server rejects sign-in,
  reopen `/mcp` and expect **Failed** or **Needs sign-in** with **Reconnect**;
  finish the sign-in, click Reconnect and expect **Connected**. Covered by
  `test_claude_sdk_host_mcp_servers.py::test_claude_sdk_mcp_panel_shows_live_state_and_reconnects`,
  with the row and merge cases in `SlashCommandMenu.test.tsx` and
  `ChatPage.composer.test.tsx`.
  Under an enterprise `managed-mcp.json` carrying the `omnigent` relay entry,
  `tests/e2e_ui/chat/test_claude_sdk_host_mcp_servers.py::test_claude_sdk_session_under_managed_mcp_config_keeps_omnigent_tools`
  starts a claude-sdk session, expects only the managed row in `/mcp`, flips it
  to **Connected** and expects the next turn to use the server. It writes the
  platform's real managed file, so it runs only with
  `OMNIGENT_TEST_CLAUDE_MANAGED_MCP=1` on a disposable machine or container
  where that directory is writable. Its `bwrap` variant gives the agent a
  `linux_bwrap` sandbox and also needs Bubblewrap on Linux; in a container, run
  it privileged so bwrap can mount `/proc`. Without the entry, expect the
  session to start without Omnigent tools and the runner log to name the
  missing entry.
  Registry states: `web/src/components/SlashCommandMenu.test.tsx` covers the
  row labels, the Sign in / Signing in… / error renderings and the Settings
  link; `ChatPage.composer.test.tsx` covers the catalog join (sign-in from the
  panel through to Connected, cancellation with retry, the Settings link for a
  token service, an unavailable service, a catalog read failure, and no
  registry read when the server has it off or no row needs it);
  `web/src/hooks/useMcpRegistry.test.tsx` covers the sign-in hook's abort and
  confirmation paths, and a reopened panel shows no state from the previous
  open. Host account state: `tests/host/test_mcp_inventory.py` (the status
  file), `tests/host/test_frames.py` (what survives the tunnel),
  `tests/server/routes/test_mcp_servers.py` (the route) and
  `ChatPage.composer.test.tsx` (row state, the new-tab Sign in, polling).
  Manually, on a host whose sign-in manager writes the status file, expect a
  host row to read **Sign-in required** with a Sign in that opens the reported
  page, and to flip to **Connected** within 5s of the file changing. With the
  registry on, attach an OAuth service
  that is not connected, select `/mcp`, expect **Sign-in required** and
  **Sign in**, complete the popup and expect **Connected**; cancel it instead
  and expect the message on the row with Sign in still offered.
- **`codex-plugin-skills`, both composers:**
  `tests/e2e_ui/chat/test_codex_plugin_skills.py::test_plugin_skill_in_both_composers_after_inventory_failure`
  installs an enabled local plugin using the real Codex CLI, moves away its
  marketplace, asserts inventory failure, then opens and selects the cached
  skill in an existing session and on the landing page. It restores remembered
  host/harness/workspace choices; it does not test picker interaction or send
  a model turn. Run through the instance with recording enabled as above.
  Requires Codex; a missing CLI is a skip, not a verified journey.
  Run the model-free process contract separately:

  ```sh
  uv run --no-sync pytest tests/harnesses/codex_native/test_skill_discovery.py --reruns 0
  ```

  Repeat with `OMNIGENT_CODEX_PATH` pointing to the CI-pinned CLI and the
  installed CLI. This covers the loaded catalog, numeric prereleases, preferred
  `local`, disable/re-enable, and uninstall with stale cache. Manually refresh
  both composers after disabling the plugin and confirm its skill disappears.
  Catalog/process checks do not prove browser rendering or live-model invocation.

- **`attachments`:**
  `tests/browser_ui/chat/test_composer_attachments.py::test_attach_supported_files_and_remove`,
  `tests/browser_ui/chat/test_composer_attachments.py::test_file_dropped_on_the_transcript_attaches`,
  `tests/browser_ui/chat/test_composer_attachments.py::test_landing_rejects_unsupported_type_and_keeps_message`
- **`dictation`, in-session composer (own environment):**
  `tests/e2e_ui/chat/test_dictation.py` streams a fake microphone through the
  server's fake transcription engine, which only the test's own server enables;
  run it with plain `uv run pytest`. It covers the button, the hotkey, Enter
  keeping the text, Escape discarding it, and insertion at the caret.
- **`dictation`, both composers and side chat (own environment):**
  `tests/e2e_ui/chat/test_dictation.py::test_speech_service_denial_falls_back_to_client_audio`
  covers a browser speech service refusing access while the client microphone
  remains available, through the buttons on both composers and in side chat.
  It streams client audio through the fake server
  engine and keeps the transcript on Enter.
  Manually on the landing page: dictate with ⌘/Ctrl+Alt+V, then press Escape
  to restore the previous draft.
- **`dictation`, desktop:**
  `web/electron/e2e/desktop_dictation_availability.e2e.js` (new-session
  composer only), run from `web/electron` after building the SPA
  (`OMNIGENT_PW_NO_SANDBOX=1 OMNIGENT_PYTHON=../../.venv/bin/python xvfb-run -a
node --test e2e/desktop_dictation_availability.e2e.js`): no mic against a
  server without dictation (on macOS, the macOS Dictation mic instead), then
  the mic dictating through a fake-engine server. Manually, for the in-session,
  new-session and side-chat composers: connect the desktop app to a default
  `omnigent server` (`/v1/info` reports `dictation_available: false`) and
  expect no mic and ⌘/Ctrl+Alt+V to do nothing on Windows or Linux. On a Mac
  expect the mic in each composer; clicking it (or, in the in-session and
  new-session composers, pressing ⌘⌥V; side chat has no shortcut) opens macOS
  Dictation with that message box focused, and the spoken text stays in it.
  Restart the server with
  `OMNIGENT_DICTATION_ENGINE=fake`, reconnect, and expect the mic, the listening
  state on click, and the fake transcript in the message box.
- **`reply-quote-cards`:** component coverage, run with vitest from `web/`:
  `web/src/lib/replyDraftDocument.test.ts`,
  `web/src/components/composer/engine/CodeMirrorComposerInput.test.tsx` and its
  `.mac.test.tsx`, and `web/src/pages/ChatPage.composer.test.tsx`
  (`Composer reply quotes in the CodeMirror editor`). Manually, with
  `chat_composer_codemirror` on: choose **Reply** on a passage, type under the
  card, step over it with ← and →, then press Backspace at the start of the
  line under it to remove it, and ⌘Z (Ctrl+Z) to bring it back. Its X also
  removes it. Send, and the message matches what the textarea sends. Repeat in
  a side chat to see its stacked quote inputs, which this doesn't change.
- **`send-shortcut`:**
  `tests/e2e_ui/chat/test_composer_submit_shortcut.py::test_submit_with_mod_enter_persists_and_is_the_only_send_gesture`,
  `tests/e2e_ui/chat/test_composer_submit_shortcut.py::test_alt_enter_inserts_newline_in_both_composers`.
  Touch and narrow layouts have no browser-level coverage; the hardware Mod+Enter
  mapping is covered by `web/src/lib/composerSendShortcutPreferences.test.ts`,
  `web/src/components/composer/ChatComposer.test.tsx` and the mobile cases in
  `web/src/projectHome/FactorySmokeJourneys.test.tsx` (`pnpm --dir web test`).
  Manually: at a phone-width window, type two lines with Enter, then press
  Ctrl+Enter (⌘↵ on a Mac) and expect the message to send.
- **`list-formatting`, both composers:** no browser-level coverage; the list
  cases in `web/src/components/composer/ChatComposer.test.tsx`
  (`pnpm --dir web test`). Manually: type `1.` then Space and expect ` 1.`;
  type an item, press Shift+Enter and expect ` 2.` on the next line; press
  Shift+Enter on the empty item and expect the marker removed. With Enter as
  the send gesture, plain Enter still sends a list; with Mod+Enter chosen,
  plain Enter continues it.
- **`model-picker` and `focus-hotkey`, keyboard:** no browser-level coverage;
  component tests `web/src/hooks/useModelPickerHotkey.test.tsx` and
  `web/src/hooks/useFocusComposerHotkey.test.tsx`. Manually: in a session and on
  the landing page press Ctrl+Shift+M and expect the model picker open; in a
  session click the transcript, press Ctrl+Shift+L and expect the message box
  focused. In a session whose gear is disabled (read-only or unreachable),
  Ctrl+Shift+M does nothing.
- **`config-cycle-hotkeys`, both composers:** component coverage in
  `web/src/hooks/useComposerConfigCycleHotkeys.test.tsx`,
  `web/src/pages/ChatPage.composer.test.tsx`, and
  `web/src/shell/NewChatDialog.test.tsx`. Manually: enter a draft, press
  Ctrl+Alt+M several times and observe the model preview advance and wrap;
  press Ctrl+Alt+E and observe effort change. In a session, press either shortcut
  three times quickly: no change request should occur during the burst, then
  only the final choice applies two seconds after the last press. Repeat with
  Enter to apply immediately, Escape to cancel, and a full wrap to send no change.
  Verify model then effort cycling applies both final choices. Wait for the
  preview to close without moving focus or changing the draft. Repeat before
  launch; reload the session to check persistence. The fork dialog has no composer cycle shortcuts; mobile
  without a physical keyboard continues to use the pickers.
- **`interrupt-and-send`:**
  `tests/e2e_ui/chat/test_interrupt_and_send.py` drives a claude-sdk session
  with the real `claude` CLI and the mock model; the store and strip rules have
  component coverage in `web/src/store/chatStore.test.ts` and
  `web/src/pages/QueuedMessagesStrip.test.tsx`.
- **`queue-and-steer`:**
  `tests/e2e_ui/chat/test_queue_steer.py::test_steer_sends_queued_message_while_busy`,
  `tests/e2e_ui/chat/test_composer_bulk_steer.py::test_bulk_steer_retries_the_whole_queue`.
  The native mid-turn notice has component coverage in
  `web/src/pages/ChatPage.userBubble.test.tsx`.
  `tests/browser_ui/chat/test_status_indicators.py::test_mobile_layout_reveals_timestamps_and_pending_steering`
  verifies their visibility without hover in the mobile layout, and
  `test_steering_explanation_reveals_on_hover_and_restores_opacity_when_read`
  verifies opacity, hover/focus reveal, wrapping and right-edge alignment in
  light/dark narrow/wide chats, then full opacity when the message is read.
- **`host-offline-hold`:** no browser-level coverage.
  `tests/server/integration/test_session_host_launch.py::test_offline_host_send_held_by_client_records_nothing`
  (plain `uv run pytest`) checks that a held send is refused with nothing
  recorded; the queue and release have component coverage in
  `web/src/store/chatStore.firstSend.test.ts` and
  `web/src/hooks/useReleaseHostHeldSends.test.tsx`. Manually: stop a native
  session's host, send, and expect a "Waiting for host" queue row with no
  failed turn; restart the host and expect the message to be sent once.
- **`sandbox-start-hold`:** no browser-level coverage.
  `tests/server/integration/test_host_session_binding.py::test_message_that_outwaits_a_sandbox_launch_is_refused_without_being_recorded`
  and `tests/server/integration/test_managed_wake_routing.py::test_message_that_outwaits_a_wake_is_refused_without_being_recorded`
  (plain `uv run pytest`) check that a held send is refused as
  `sandbox_starting` with nothing recorded; the hold, resend timer and failure
  paths have component coverage in `web/src/store/chatStore.test.ts`. Manually:
  send to a managed session while its sandbox provisions, switch to another
  session, and expect the message to be sent once the sandbox is up.
- **`browser-pointer-queue`, desktop:** manually hold an agent turn open, then
  send a normal composer follow-up and two pointer instructions (Send and Enter).
  With Always steer off, all three stay queued and the popup says "Queued for
  agent." After the turn ends, verify FIFO delivery and each pointer screenshot.
  Repeat in a fresh session with Always steer on: both entry points send while
  busy and the pointer popup says "Sent to agent." If older messages are already
  queued, new pointer instructions must join them even with Always steer on.
  With Annotate or Draw instead, the request waits above the composer while the
  turn runs and sends once it ends; after a reload it comes back for Retry or
  Remove.
- **`pi-compact`:** in a Pi session, start a long turn, type `/comp`, press Tab,
  then Enter. With Always steer off, confirm `/compact` queues; use Send now to
  interrupt and compact. With Always steer on and an empty queue, Enter should
  compact immediately. During compaction, send a follow-up in each mode: normal
  queue mode keeps its queue row; Always steer hands it to Pi. Both should run
  once after compaction. Repeat the queued flow while viewing another session.
- **`draft-persistence`:**
  `tests/e2e_ui/chat/test_draft_survives_incoming_messages.py::test_mid_typing_answer_survives_arriving_prompt`
- **`prompt-history`, in-session composer with a keyboard:**
  `tests/browser_ui/chat/test_composer_acceptance.py::test_prompt_history_preserves_drafts_during_real_arrow_navigation`
  checks wrapped-text caret movement, empty-composer recall, and edited recall.
  Multiline, whitespace, quotes, and queued drafts have component coverage in
  `web/src/pages/ChatPage.composer.test.tsx`. The new-session and side-chat
  composers have no prompt recall; the vendor terminal owns its own history.
- **`edit-sent-message`:**
  `tests/e2e_ui/chat/test_edit_sent_message.py` covers editing a message with
  an image (only its text is copied), editing mid-turn, and side chats. The
  replace-draft dialog, pending messages, other authors, and read-only composers
  have component coverage in `web/src/pages/ChatPage.userBubble.test.tsx`,
  `web/src/pages/ChatPage.composer.test.tsx`, and
  `web/src/components/chat/SideChatPane.test.tsx`. Grid session panes and
  sub-agent Workspace tabs render the same `SideChatPane`, whose Edit logic has
  component coverage; their own wiring is checked by hand. Open a writable
  Workspace tab, click Edit on a message you sent there, and confirm that tab's
  composer fills while the main one stays empty. In a grid pane, Edit fills that
  cell's composer, which shares the session's draft: after switching to the
  full-screen view, the same text, tags and review comments show in its composer.
- **`delivered-send-recovery`, in-session composer (desktop and mobile):**
  `tests/e2e_ui/mobile/test_composer_after_unacked_send.py::test_composer_stays_empty_after_delivered_but_unacked_send`
  runs with a phone viewport. Run the same lost-ack journey at a desktop viewport
  for the desktop entry point. The restore/delivery ordering and preservation of
  user edits are covered in `web/src/pages/ChatPage.composer.test.tsx`.
  `tests/e2e_ui/mobile/test_offline_send_failure_card.py::test_failure_card_clears_once_reconnect_recovers_the_delivered_send`
  cuts the browser's network while the server holds the send for a runner
  relaunch, then checks the failure card clears when the reconnect shows the
  delivered turn.
  A send cut off by a reload is covered in `web/src/store/chatStore.test.ts`.
- **`managed-first-input`, new-session composer (own environments):**
  `tests/e2e_ui/start_session/test_managed_first_input_tab_close.py::test_managed_first_input_runs_after_browser_closes`
  closes the entire browser during provisioning, on both the creating replica
  and another replica. It requires a persisted reply before opening a fresh
  browser, then checks reload for duplicates.
  `tests/e2e_ui/start_session/test_managed_first_message_routing.py::test_managed_first_message_rebinds_live_stream_across_replicas`
  keeps the tab open and requires two live turns across the replica handoff.
  `tests/e2e_ui/start_session/test_managed_initial_attachment.py::test_managed_initial_attachment_survives_browser_close`
  covers attachments with an SDK agent and the real native Codex CLI (Codex and
  tmux required).
  `tests/e2e_ui/start_session/test_managed_startup_followups.py::test_startup_followups_survive_browser_close`
  sends three messages during provisioning with both harness types, closes the
  browser, and verifies ordered input delivery and a fresh-browser reload.
  `tests/e2e_ui/start_session/test_managed_initial_attachment.py::test_failed_launch_hands_the_message_and_attachment_to_a_new_session`
  fails the launch, checks **Not delivered** live and after reload, and copies the
  message and attachment to New Chat.
  These tests use real servers, host, runner and browser; only
  cloud allocation and model output are local substitutes. Backend coverage in
  `tests/server/integration/test_managed_startup_inputs.py` checks native
  transcript ownership, bundle uploads, recovery, access revocation and deletion,
  plus failed inputs in the snapshot.
- **`launch-action-required`, session chat transcript:**
  `tests/browser_ui/chat/test_status_indicators.py::test_action_banner_follows_the_launch`
  shows the snapshot's instructions in the banner and clears it when the stream
  moves on. Component tests in `web/src/pages/ChatIndicators.test.tsx` cover
  dismissals, and
  `tests/server/integration/test_host_session_binding.py::test_managed_launch_action_required_reaches_snapshot_and_stream`
  covers the server. Nothing in this repo emits the stage, so a live check needs
  a deployment that does.
- **`cancel-sent-prompt`:** no browser-level coverage. Component tests in
  `web/src/pages/ChatPage.composer.test.tsx` cover the restore, the take-back
  after a refused stop through the real store (including after a session switch,
  an added attachment, and Enter while the stop waits), queue recall, key
  repeats and the no-op cases; `web/src/components/chat/cancelSentPrompt.test.ts` covers which
  prompts come back. Manually, give the mock model a delayed reply, send a
  prompt, and press Ctrl+C in the empty message box before the reply: the turn
  stops and the prompt is back. While a turn runs, send a follow-up so it
  queues, then press Ctrl+C: it comes back and Interrupt stays. Select text and
  press Ctrl+C: it copies. In the Windows and Linux desktop app, Edit > Copy is
  also bound to Ctrl+C; the page still gets the key (checked on Linux with an
  OS-level key press), and with nothing selected Copy does nothing.
- **`new-session-hotkey`:**
  `tests/e2e_ui/sessions/test_new_session_hotkey.py::test_new_session_hotkey_from_focused_composer`
- **`import-bundle`:** no browser-level coverage; the web unit tests for the
  Create custom agent and new-session dialogs cover it. Manually: open the agent
  picker's custom agents, then Create custom agent → Import bundle, and pick a
  `.tar.gz` of an agent directory. Expect the dialog to close with the agent
  selected, and the agent still listed after a reload. A bundle named like a
  server agent keeps the dialog open with the server's reason.
- **`mobile-labels`, new-session composer:**
  `tests/e2e_ui/mobile/test_composer_model_label_stop_overlap.py::test_new_session_composer_collapses_labels_to_icons_on_mobile`
- **`space-quotes`:** `tests/e2e_ui/spaces/test_space_selection_actions.py` drives
  keyboard selection to the actions, and touch only as a tap-focused, programmatic
  selection; native long-press and selection-handle behavior is not verified. No
  browser test drives the quote reaching the composer.
  `web/src/lib/spaceComposerQuotes.test.tsx` covers quotes reaching the session's
  composer once it can take them, `web/src/pages/ChatPage.composer.test.tsx` the
  composer accepting a queued quote, `web/src/components/chat/SelectionPopup.test.tsx`
  the Reply / Ask in side chat buttons, and `web/src/shell/NewChatDialog.flow.test.tsx`
  ("starts the session from a full screen space's Create session menu as Start does")
  the Create session menu. `web/src/lib/spaceComposerDock.test.ts` covers the
  composer popover's placement and reopening, `web/src/spaces/host/SpaceComposerPopover.test.tsx`
  its closing, exit, parked-upload notice, phone sheet and draft badge,
  `web/src/pages/ChatPage.composer.test.tsx` the composer keeping its draft across
  the move, Escape closing the popover and its controls staying in the Open
  session menu, and `web/src/spaces/host/spaceSession.test.ts` and
  `SpaceFrame.test.tsx` the Reply paths.

## Gotchas

- Test touch sizing with a real touch device or browser touch emulation; resizing
  a mouse browser alone does not enable it.
- The context breakdown needs a finished turn: before one, the ring is hidden.
  Its estimates come from stored content, so they can exceed the measured total
  (Other then reads ~0) and do not track the harness's own trimming.
- Session link pins live in this browser's storage, so another device or
  browser shows none. The menu lists only loaded transcript history.

- The launch action banner appears only on deployments whose launch code
  reports it; Omnigent's own sandbox providers never do. Its text comes from the
  deployment, so check the wording there rather than in the web UI.
- Session choices and server-stored project defaults are separate from local
  YAML and the shared-preference foundation; see
  [Preferences and config defaults](./preferences.md) for those boundaries.
- Chat `/new` is local navigation, not a message to the agent. Native TUI
  `/new` is unchanged.

- The in-session and new-session composers are different surfaces. A change to
  the pill, tooltip, configuration menu, or effort picker in one does not reach
  the other. Verify both, plus the mobile layout. The Fork dialog repeats the
  model, effort, and permission-mode pickers for native targets; check it too.
- "New session" in a test name can mean a session with no turns yet, not the
  landing page. Check which surface the test opens.
- Tooltip changes need a hover after the picker closes, not only on first load.
  A tooltip that returns after clicking away is a regression.
- Effort exists only for some harnesses. Check at least one harness with effort
  and one without, since the pill and tooltip rows change.
- Ctrl+Shift+M and Ctrl+Shift+L use Ctrl even on macOS, unlike the ⌘/Ctrl+Alt
  chords. All of them yield to a focused terminal or code editor, so press them
  with the transcript or composer focused.
- A refused model or effort change rolls the pill back to the applied setting.
  There is no separate error control to inspect.
- Codex effort can change from the terminal as well as the composer. Confirm the
  terminal command actually landed before blaming the mirror.
- The mock environment configures Claude and Codex only. Other harnesses'
  catalogs need real CLIs or credentials.
- Creator groups appear only for ten or more models from at least two
  creators, so Claude and Codex catalogs normally stay flat. A model whose IDs
  don't name a known creator (a router alias such as Pi's `radius/balanced`)
  lands in Other models; that is expected, not a missing catalog.
- The Claude and Codex pickers here list the native harnesses' catalogs. A
  `claude-sdk` or `codex` SDK worker has no picker of its own, so don't verify
  its models here: see the smart routing note in the [index](./README.md#not-yet-mapped).
- An enterprise `managed-mcp.json` affects every Claude Code process on the
  machine, including other test runs. Don't deploy one on a shared developer
  machine; the managed `/mcp` journey needs a disposable container or VM.
- The managed MCP picker uses only the administrator's registry; it does not
  add arbitrary MCP URLs or enable itself from existing GitHub/Databricks
  connections. Bearer-token accounts must be connected in settings first.
- Managed MCP browser tests stub launch and authentication. They prove composer
  wiring; the HTTP integration test proves the real provider boundary.
- Dictation normally uses browser speech recognition, with server fallback
  when unavailable or the browser speech service fails. Audio still comes from
  the client device; choosing a remote host does not change the microphone.
  Denying microphone permission must not start a fallback recording.
  The desktop app uses the server, falls back to macOS Dictation on a Mac,
  and hides the button elsewhere. A
  verification instance without a transcription engine depends on browser
  support; a missing microphone there does not prove that dictation is
  unavailable on a configured server.
