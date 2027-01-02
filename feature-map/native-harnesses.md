# Native harnesses

Omnigent runs twelve vendor coding CLIs as native harnesses. A user can start
each one from the web new-session picker or from the command line with
`omnigent <name>`, then chat with it in Omnigent while its own terminal runs
alongside. The harnesses share one set of user journeys (launch, sign-in state,
model and effort choice, approvals, resume, terminal, and cleanup) but each
implements them separately, so a fix for one harness does not reach the others.

## Sub-features

- `launch-web`: pick the harness in the new-session composer and start a session.
  For automatically created Claude agent terminals, `claude_empty_stdin_shell`
  (off by default) gives the Bash tool empty stdin through packaged shell scripts.
  The runner reads the flag at each launch. Local `omnigent claude` commands and
  REST-created terminals are excluded and keep their existing behavior.
- `picker-curation`: server config `restrict_to_agent_names` limits and orders
  what New Chat offers, and `default_agent_name` pre-selects one for a user
  with no remembered pick. Curated, the menu is one flat list with no Harnesses
  heading, no "Other..." submenus, no "Create custom agent" entry and no Smart
  Routing entry; a name matching nothing shows an empty state and logs at
  startup, while a failed agent fetch says so rather than blaming the
  deployment. A returning user's cached picker stays closed while `/v1/info` is
  pending, including behind the embedded app's offline stand-in, so the full
  roster never shows ahead of the curation (a failed probe falls back to the
  uncurated picker); "Hide unconfigured harnesses" and the per-entry hides in
  Settings > Appearance apply to the curated list too. A remembered pick the curation drops falls back to the
  configured default carrying that agent's own brain harness, never the
  rejected agent's, and a project's configured agent outside the curation is
  reported unavailable until the user picks an offered one. Display only;
  [automations](automation-templates.md) share this curation while preserving
  saved selections on edit. Project-settings pickers are unchanged.
- `agent-instructions`: supported native startup paths preserve authored instructions
  and add shared guidance for showing workspace screenshots. On a fresh launch,
  Claude Code reads Omnigent’s instructions and the caller’s final inline prompt,
  in that order, from a private file via `--append-system-prompt-file`. On resume
  or when the caller supplies a prompt file, Omnigent delivers its instructions
  through `SessionStart` and Claude handles the caller’s prompt flags. Pi authors
  can keep or replace its base prompt and disable automatic context files. Codex
  authors can leave out the host user's ambient `~/.codex` configuration.
- `long-term-memory`: on a server with memory on, Claude Code, Codex, Pi and Antigravity
  sessions start with a note on the `memory_*` tools and a quoted index of up to
  100 saved memories (path, short description, last-updated date; the session's
  project first), and can save and recall memories across sessions and
  harnesses. In **Settings > Manage memory**, you can view and delete saved
  notes. When the server offers **Use managed memory**, you can turn it off
  for your workspace without deleting your notes. With memory off, or against
  a server without memory support, new sessions get neither the
  tools nor the note. `memory_search` is offered only when the server's memory
  backend can search; the default backend cannot.
- `pi-host-mcp`: managed Pi sessions (pi-native with an Omnigent provider, and the
  Pi gateway executor) also get the MCP servers configured for Claude Code, Codex
  and Cursor; the user's own `~/.pi/agent/mcp.json` entries win and it is not written.
- `pi-claude-plugins`: with `OMNIGENT_FEATURES=pi_claude_plugins` in the environment of
  the host or runner process that launches Pi, managed Pi sessions (pi-native and the
  Pi gateway executor) load the skills, `/<plugin>:<command>` (the command name is the
  path under `commands/`, or the frontmatter `name` when set, as plugin command discovery
  names them)
  prompts and Pi packages of the Claude Code plugins enabled for the user. Disabled
  plugins stay out, and a resource the user's Pi settings already list by the same
  path is not added again. Excluding one resource of a plugin is not supported yet:
  disable the plugin in Claude Code to drop it.
- `claude-managed-mcp-relay`: on a machine with Claude Code's enterprise
  `managed-mcp.json`, Claude Code refuses `--mcp-config`, so Claude native
  sessions (web-launched and `omnigent claude`) reach Omnigent's tools through
  the file's `omnigent` relay entry (`docs/CLAUDE_MANAGED_MCP.md`). Without a
  usable entry the session still launches, without Omnigent's tools, and the
  launch logs a warning naming the missing entry. claude-sdk applies the same
  check (see [Composer](./composer.md)).
- `claude-caller-settings`: both `omnigent claude --settings <file-or-json>` and
  Claude sessions with `terminal_launch_args` compose caller settings before launch.
  File paths resolve in the terminal workspace; later caller values win, then
  Omnigent's bridge values win conflicts. Caller hooks precede bridge hooks and a
  caller status line follows bridge context capture. The selected CLI must support
  the read-only `--bare doctor` check. Unsandboxed validation supports commands
  named `claude`, directly or through parsed `env` wrappers. Sandboxed automatic
  launches also require a command that resolves to `claude`; opaque wrappers are
  refused because they can hide Claude's working directory or config home. Use a
  supported command or the default launch. Sandboxed sessions also can't move into
  or out of a worktree (`EnterWorktree`/`ExitWorktree` are refused), because that
  would move the transcript out of its pinned folder. CLI composition
  requires an upgraded runner. Invalid merged settings refuse startup with a
  configuration error. Unreadable or malformed inputs keep their original argument
  and emit a warning without settings contents.
  Coverage: `tests/harnesses/claude_native/test_caller_settings.py`,
  `tests/harnesses/claude_native/test_claude_native_settings_validation.py`,
  `tests/runner/test_comment_relay.py` (CLI route),
  `tests/runner/test_app_claude_native_launch_args.py` (automatic launch), and
  `tests/e2e/test_claude_native_deleted_runner_cwd_e2e.py` (real Claude, own environment).
- `launch-cli`: `omnigent <name>` starts the harness in the user's terminal with
  an Omnigent session behind it. With `OMNIGENT_SESSION_ENV_PASSTHROUGH=NAME,...`
  the named shell variables reach only the new runner that command launches; a
  reused live runner keeps its launch values, and a later server-driven restart
  starts without them.
- `gateway-attribution`: Unity Gateway requests name the coding agent and the
  interface that created its session: desktop app, web UI, mobile, or CLI.
- `gemini-gateways`: configure native Gemini URL/key or Databricks profile routing,
  repair conflicting defaults, and keep the connection across tool turns.
- `needs-auth`: a harness without usable credentials is shown as needing
  sign-in, with a repair hint, instead of failing after launch. A harness the
  host has not configured can be hidden from the picker. When harness repair is
  enabled, Settings → Harnesses shows the missing credential as an actionable
  card; its Reconfigure control and full-card click replace a separate banner action.
- `cli-unresponsive`: a host CLI that resolves but does not answer its
  `--version` check (for example, a wrapper waiting at a setup prompt) reads as
  "did not respond", not outdated. New Chat keeps the harness selectable with a
  notice and no **Set up** action, and launches and resumes still start the CLI,
  so its own prompt shows in the terminal. Settings → Harnesses labels the card
  **CLI did not respond**. With `harness_install` enabled on a non-sandbox host,
  the card and its gear open the harness settings, whose warning offers no
  Install, Update or Reconfigure action and marks the credential **Not checked**.
- `new-chat-setup`: with `harness_install` enabled, New Chat’s **Set up**
  action opens the shared Reconfigure flow in place for native agents on
  connected user hosts when a fix is available. Missing binaries install before
  authentication; success refreshes readiness without leaving the composer. SDK
  agents and managed-host agents keep the setup checklist. With the flag off,
  New Chat shows the CLI setup guidance.
- `account-management`: Settings harness cards show the non-secret account label
  reported by the connected host (email, plan, organization, or provider names).
  An expired Codex account offers **Sign in again**. Codex sign-in opens a
  device-code modal with an HTTPS sign-in link, one-time code and copy actions,
  expiration countdown, Cancel, and Try again; a `login_busy` response resumes
  polling the active login. Configured Codex and Claude subscriptions offer
  **Switch account** behind a confirmation; Claude includes an optional email
  hint that is copied into the `--email` command. The server owns the
  `/v1/hosts/{host}/harnesses/{harness}/login` start/status/cancel routes and
  `/logout`, plus `/v1/hosts/{host}/harnesses/accounts/refresh`. Hosts never
  probe accounts on their own: an enabled server requests one probe after
  connection, and Settings requests one when Harnesses opens or its selected
  host changes. The server reuses a successful result for 60 seconds. Account
  metadata and these routes are available only while harness repair is enabled
  and the connected host advertises support; older hosts receive no probe, and
  older servers or flag-off servers never cause a new host to spawn one.
- `isaac-credential-detection`: harness setup offers Isaac when host-side
  Databricks detection finds a matching credential, and fails open for older
  hosts or servers that cannot report detection results.
- `picker-entry-visibility`: the user hides individual harnesses and agents from
  every agent picker (new chat, automation, project default) in Settings →
  Appearance, per device. Independent of the readiness filter above, which only
  drops rows that cannot launch.
- `model-and-effort`: the harness's own model catalog, and reasoning effort where
  the harness declares it. The web picker should offer what the CLI offers.
- `smart-routing`: Pi applies the chosen route before inference from the
  composer or native terminal; a tool turn and follow-up retain history.
- `genie-permission-modes`: a `genie` session starts in the mode New Chat
  picked (Ask for approval, Approve for me, or Full Access; see
  [composer](composer.md)), and Genie's own sandbox enforces it. Approve for me
  lets Genie's reviewer decide; without one the user is asked, and an
  automation refuses instead of waiting. An automation set to Ask for approval
  still waits for its owner, as can Full Access under an admin policy that
  forces approval. Sessions an agent or an automation
  starts ask, except that an automation with no saved mode uses Approve for me.
  The host's Genie admin policy (`/etc/genie/requirements.toml`) still bounds
  the mode at session start. Genie's command, file-change and question cards
  name Genie, not Codex.
  Coverage: `tests/inner/test_genie_executor.py` (thread settings, admin policy,
  reviewer fallback), `tests/server/scheduled/test_fire.py` (automation defaults),
  and `web/src/shell/NewChatDialog.test.tsx` (the picker). Drive it live in a
  lane with Genie 0.6.0 against the mock workspace.
- `approvals`: tool calls the harness gates show an approval card in chat, and
  the answer reaches the harness. Shared relay calls exclude their own human
  approval waits from the five-minute execution budget. A pending approval
  stays pending past five minutes; rejection or expiry does not run the tool.
  Cancellation or a disconnected caller releases that call's pending approval.
  Claude runs the Omnigent tools in `omnigent/native/unprompted_tools.py`, and
  scheduled-task create and update, without its own prompt or auto-mode check:
  the journal, timer, reminder and workflow tools, reads, and changes to the
  session's own work and the user's own listings and Inbox. Its memory hook does
  the same for the session's own `memory_get`, `memory_list` and `memory_write`.
  Omnigent's policies still apply to them, and so do explicit ask and deny rules
  and hooks. Plan mode still asks for them on purpose: its prompt reaches hooks
  exactly like one an explicit ask raised, so answering it could override that
  ask. Codex pre-approves the same tools in every mode unless its launch
  arguments, the user's Codex config or managed config set their `approval_mode`
  to `prompt`; it reads memory without a card but asks before `memory_write`.
  `sys_scheduled_task_delete` and `sys_session_update` keep the harness's prompt,
  since they can delete another automation or archive another session. In a
  person-started automatic or full-access session, including Claude SDK with
  a verified live worker, routine edits and continuations in another owned
  session in the same project can proceed without a second prompt. Target
  permissions and administrator policies still apply (see
  [Automations](../docs/AUTOMATIONS.md)). Pi has no approval prompts of its
  own. In Omnigent's `ask` mode (`--omnigent-approval=ask`, where Factory roles
  on Pi start; see
  `project-create-run-on` in [sessions](sessions.md)), the server asks before
  Pi's own tools except reads and `manage_todo_list`, and before
  `sys_terminal_launch`, `sys_terminal_send`, `sys_session_create` and filing on
  another board. In this mode Pi also keeps the scheduled-task review.
- `questions`: Claude's questions show an answer form in chat. An answer
  submitted during a brief Omnigent outage still reaches Claude. If the web
  question can't be shown or its wait expires, Claude receives a request to
  ask in chat text.
- `parent-questions`: the live default-off `child_questions_to_parent` flag lets
  Claude native and Codex native children send `child_question` for a direct
  parent's `sys_session_answer_question` answer within 60 seconds. Claude SDK
  shares this flow; pass-up, expiry or failed delivery preserves the human card.
  Parent answers claim the shared delivery boundary before forwarding. A parent
  that already claimed its handoff wins against a competing UI holder after a
  release wait capped at one second; an unsent timeout restores the handoff.
  A router holding the claim prevents an SDK parent from sending a second verdict.
  Human answers wait asynchronously for up to five seconds, then recheck; a still-held
  claim returns retryable 409, and the REPL restores the prompt.
  The router's `session_prompt_answer` tool can decline or cancel prompts and answer
  plain questions. The server refuses every other accept, and a person answers it;
  Claude SDK prompts (permission and MCP prompts) refuse all router answers.
  Pi select dialogs, including project-folder trust, require a person for acceptance.
- `devin-questions`: Devin's native question picker appears in Chat and Inbox;
  selected options and custom answers return to the running tool.
- `resume`: resume a previous conversation from the CLI (`--resume`, or a bare
  `--resume` picker that lists only this host's sessions) or by reopening it.
- `pi-rebuilt-tool-names`: Pi forks and cold resumes keep matching tool names
  when rebuilding tool results, as required by Gemini. Results stay after their
  calls, ahead of messages sent while a tool ran. Unmatched outputs become
  labeled recovery text so missing calls do not block continuation.
- `steer`: sending while the harness is mid-turn steers the active turn.
- `chat-render`: the harness's output renders in chat like other harnesses.
  A single-file tool row (Read, Write, Edit) shows its path as a dotted link;
  clicking it opens that file in the workspace viewer without expanding the
  row. Absolute paths show and open workspace-relative under the session root
  and host-absolute outside it; they stay plain text until the root is known.
  Other tool rows follow [Tool calls in chat](./tool-calls.md).
  Shell commands and multi-file patches have no file link. A shell row shows
  the command (a script's first line and "+N lines") and expands to a
  terminal panel with the command, its output and exit status, in the
  Settings terminal theme.
- `working-status`: quiet work stays working; waiting for input is explained;
  completion, interruption and process exit settle the indicator. A following
  turn and reconnect must not leave a stale idle or working state. The sidebar
  status follows these rules:
  - Claude: the status Claude Code reports for itself (OSC 7501) decides
    working, idle and waiting for input, with four exceptions. A background
    shell still running after its turn keeps the session working until it
    exits. A background agent still running after its turn reports `waiting`:
    the sidebar keeps the session working, Chat says "Background agent running"
    with the agent's description instead of "Working…", a follow-up is sent at
    once rather than queued, and a headless `-p` run keeps waiting until the
    agent finishes. A prompt that a turn waits on in Claude's terminal, with no
    card in Chat, shows "Needs response" and its tooltip names the prompt. A
    sign-in block after a failed turn shows the turn as failed, not working.
  - Codex: an active goal keeps the session working between turns, and a
    background terminal keeps it working after its turn until it exits. A goal
    stopped by its usage or budget limit fails the session, and so does a
    system error that Codex reports outside a turn; during a turn, the turn's
    own outcome decides.
  - Background work shows a static terminal icon, not the working spinner, with
    the tooltip "Working in the background", so a dev server left running doesn't
    read as a busy turn. Chat ends with the same icon and "1 background task
    running". Output from the ended turn that the viewer hasn't seen shows the
    unread dot instead until the session is opened. The composer lists running
    Claude background shells and Codex background terminals as "1 background
    task" with each one's command. Claude's list changes when a turn ends;
    Codex's changes within a few seconds of a terminal starting or stopping.
  - Claude: while a turn runs, Ctrl+B in the Chat composer (Control on macOS
    too) or ⌘K "Run in background" moves the running shell command or agent to
    the background, as Ctrl+B does in Claude's terminal; the turn then finishes
    and the composer lists the task. Other harnesses, read-only viewers and
    servers that don't advertise `run_in_background` don't offer it, and a
    failure shows a "Couldn't run in background" toast.
  - Answering a prompt in Chat or the Inbox clears "Needs response" from the
    row, its status group, the dock badge and the Inbox count at once. If the
    answer fails to send, the prompt shows again. A session the sidebar had not
    loaded yet, such as one in a collapsed project folder, updates with the
    next session-list refresh instead.
- `side-chat`: Codex forks an ephemeral native thread through `/side`; follow-ups,
  including those sent while it works, stay in that thread, and closing it
  leaves the parent usable. Sending another message or choosing Resume reopens
  a closed side chat, restoring saved context when its native thread is gone.
- `codex-async-questions`: each Codex `request_user_input_async` question shows
  a card in Chat and Inbox that leaves the composer usable, like the Codex TUI's
  queued-question picker. A card closes when the question is answered from the
  card or the TUI picker, when the user sends any other message, when Cancel is
  pressed (Codex keeps working), or when the turn ends. A server whose
  `/v1/info` lacks `codex_nonblocking_decline` shows no card, so answer in the
  terminal.
- `codex-plan-mode`: Codex starts in, or switches to, its own Plan mode from the
  composer's Plan row; see `plan-mode` in [composer.md](./composer.md).
- `cleanup`: stopping, cancelling, or idling a session reaps the harness's
  helper processes and per-session files.
- `claude-rewind`: Claude Code native `/rewind` from the web composer (see
  `slash-rewind` in [composer.md](./composer.md)) opens a new session whose own
  Claude pane resumes a transcript rebuilt from the kept items. The original
  session's pane is neither rewound nor stopped: it keeps the full
  conversation, a message sent there resumes it, and otherwise it closes on
  idle reap. Unlike a native `/clear`, the terminal does not move to the new session.
- `claude-terminal-rewind`: Claude Code's own `/rewind` run in the terminal
  (Restore conversation) opens a fork of the session up to the last kept
  reply, moves the terminal to it, and sends chat viewers there with a notice on
  the old session, which keeps the full conversation. Claude writes nothing to
  its transcript when it rewinds, and the pane's dialog and restored draft are
  not trusted (a cancelled dialog looks the same), so the chat follows one
  prompt later: when the next prompt continues from an earlier record. A rewind
  to before the first prompt continues in an empty fork of the same session,
  shared as it is. Rewinding only the code or summarizing is not a rewind. Needs
  the server feature `terminal_rewind_continuation`; off, or on an older server,
  a rewind is left as it was. If the terminal transfer's result is lost, or a
  repeated rewind finds the terminal already moved, the session stops forwarding
  and logs an error until someone checks which fork owns the terminal; another
  rewind does not clear it, and a runner restart forwards again, so check the
  newest fork first. To drive it: in the session's Terminal run `/rewind`, pick a
  message, choose Restore conversation and confirm, then send the next prompt.
  Check that the chat moves to a new session holding history up to that point and
  the new prompt, and that the old session shows a notice linking to it. Cancelling
  the dialog instead must leave the chat where it is.
- `idle-reap`: a finished native pane left alone past the idle window closes
  with its forwarder, helper server and tool relay; the next message brings it
  back with the conversation. Kimi is exempt; live work and open prompts stay.
- `subagent-discovery`: Claude children appear under the agent that spawned
  them, including forked slash commands and delayed spawns; an unresolved
  spawn does not keep an idle runner re-reading unchanged conversations.
- `disconnect`: startup waits and active operations settle when their native
  connection ends; reconnect can receive fresh events. Distinguish a native
  CLI disconnect, a runner going offline, and a browser stream reconnect.

- `launch-settings`: Settings → Harnesses → a configured Claude or Codex →
  Settings (or its card's gear). One Startup configuration block shows Command,
  Environment, and Arguments, unmasked and read-only, with the selected host's source.
  Env wrappers are split into these fields, without a duplicate raw invocation.
  Sessions can add to or override these host defaults. Project config can
  choose the default harness, but commands and arguments come only from user config.
  Codex's `harness.codex-native.app_server` (`command` plus `args`) is a separate,
  config-file-only wrapper for its session app-servers, its model and account probes,
  and background titles. Omnigent appends the Codex arguments (`app-server …`, or
  `exec …` for titles), so the wrapper must pass them through. Unset runs Codex directly.
  Other harnesses keep their credential card only.
- `skill-contents`: open plain or plugin skills to read their SKILL.md markdown,
  with loading, truncation, unavailable-host, and older-server states.
- `codex-plugin-skills`: enabled Codex plugin skills remain selectable in both
  web composers when marketplace inventory fails; disabled or uninstalled
  cached plugins do not become invocable.

- `mcp-tools`: expand a configured or plugin MCP server to probe its tools,
  with connected/auth/timeout/unreachable/unsupported and mixed-version states.

- `plugin-inventory`: installed Claude plugins, including disabled and hook/command-only plugins, report metadata and bundled skills/MCPs in Settings → Harnesses.
- `harness-settings-navigation`: Harnesses is available in Settings and through
  direct links. On a deployment that trims built-ins with
  `OMNIGENT_SEEDED_AGENTS`, it lists only harnesses whose agent is kept or that
  a pickable agent runs on; a direct link to another one shows the grid, and
  Settings drops Harnesses when none is left. The import review modal's See
  more opens Harnesses and dismisses the modal. Import sessions contains only
  session imports.
- `space-tools`: with the server's `spaces` feature on, native sessions get the
  `sys_space_*` tools and the `space` framework skill, like other builtin tool
  groups. A runner whose server doesn't advertise spaces drops the group (and the
  skill with it) from the agent and its sub-agents, and bundles that set
  `tool_groups.spaces: false` (the researcher) never offer them. A policy that denies
  the tools (as the proactive agent's does) refuses each call; it does not hide the
  tools or the skill from the agent.

## How to get to it (user POV)

**Web:** start a new session, choose the harness in the harness picker, open its
configuration for model and effort, and send. Approval cards and the Terminal
view appear in the session.

**Gateway attribution:** start a fresh Claude Code or Codex session from the
desktop app, browser, iOS/Android app, and CLI. The session keeps that creating
interface across resumes; backend children inherit it, and a fork records the
interface creating the fork. Gateway requests carry `Databricks-Custom-Coding-Agent`
(`claude-code` or `codex`) and `Databricks-Custom-Client-Surfaces`: `omnigent-desktop`,
`omnigent-web`, `omnigent-mobile`, or `omnigent-cli`. Sessions with no known
creating interface use `omnigent` as a fallback.
Routes configured by ug retain the additional `ug` surface.

**Reminders:** on a server with `automations_v2` and `one_time_automations`,
ask a native session to remind it later ("remind me in 45 minutes to check CI").
The agent calls `sys_reminder_set` and the message arrives in the same session at
the resolved time. Native Claude Code (outside plan mode) and Codex set it without
an approval card, like their journal and timer calls. Elsewhere a card shows the
time and the full message first, unless the session's harness doesn't ask a
person, as `docs/AUTOMATIONS.md` describes. See the reminder recipe under "Driving it with
the repro environment".

**Agent instructions:** supported native startup paths add Omnigent's guidance
to embed existing workspace screenshots in replies using their real file paths.
After upgrading, start a new session or restart/cold-resume an existing one to
load this guidance. Reopening the Terminal view alone does not update a running
process.

For Pi native, launch an agent whose spec contains inline
instructions or references a bundled instruction file. Reopen its terminal and
check the same authored role is present once. For a custom Pi-native agent,
`executor.context_files: false` excludes automatic workspace/global notes, and
`executor.system_prompt_mode: replace` replaces Pi's base prompt. Explicit agent
instructions remain; these options do not restrict file access or extensions.
The `omnigent pi` wrapper also appends its own startup instructions.

For a custom `codex` or `codex-native` agent, `executor.config.minimal_config: true`
starts new sessions without the host user's `~/.codex` MCP servers, plugins,
hooks, `AGENTS.md` and rules. The login, provider routing and an explicitly
selected Codex profile still apply. For a `codex-native` agent, type `/mcp` in its
Codex terminal: a personal server from `~/.codex/config.toml` is absent and
Omnigent's server is listed. A session that already started keeps its earlier
private Codex home.

**Long-term memory:** on a server started with `OMNIGENT_FEATURES=memory`, start
a Claude Code session from New Chat or with `omnigent claude` and ask it to
remember a preference; it calls `memory_write`. Then start a new Codex or Pi
session, from New Chat or `omnigent codex` / `omnigent pi`, and ask about the
preference without mentioning memory. Its startup instructions list the saved
path, and it reads the memory with `memory_get`. The note and the path list are
built once per launch, so a session started before the save finds the memory
only with `memory_list` (or `memory_search` on a backend that can search). With
memory off, the same sessions show no memory tools and no note. A session shared
with someone who can add input refuses the memory tools.

Open **Settings > Manage memory**, or search Settings for "memory" and select
**Managed memory**. Notes show as folders built from their paths; open the folders
on the note's path, which load as they open, and select the note to read it. On a
backend that supports search, enter words to find a flat list of ranked matches
or a leading `/` to filter by path prefix. Other
backends offer path-prefix filtering. Turn off **Use managed memory**. The
current session can no longer read or write memories, but its chat history stays
intact. New Claude Code and Codex sessions follow their own memory settings and
skip the offer to import local notes. You can still view notes, select them
across pages and delete them in Settings.

**Managed MCP config (Claude):** on a disposable machine whose Claude Code
reads an enterprise `managed-mcp.json` containing the documented `omnigent`
entry, start a Claude Code session from New Chat and another with
`omnigent claude`, then ask each to use an Omnigent tool. Remove the entry and
start another session from each surface.

**Working status:** watch the session's Chat indicator after sending from the
new-session composer, an existing-session composer, or the agent terminal.
Switch Terminal → Chat, close/reopen the viewer, and reload during quiet work.
Repeat the Chat and header-menu Terminal paths at phone width. A locally
launched `omnigent claude` session is a separate launch path; inspect its linked
Chat session as well as the local terminal.

**Sidebar status rules:** keep the sidebar in view. In a Claude session, ask
for `sleep 60` in a background shell and let the turn end: the row shows the
terminal icon until the sleep exits. In a Codex session, set a goal with several
steps, then have Codex start `python3 -m http.server 8765` in the background:
the row stays working between turns and while the server runs, and goes idle
once both end. While the server runs, the composer shows "1 background task"
with its command, the same list Codex shows for `/ps` in its terminal.
In a Claude session in Chat, ask for `sleep 120` in the foreground; while the
turn is busy, press Ctrl+B in the composer, or, with the QuickPick palette
preview on, run ⌘K "Run in background". The turn ends and the composer lists
"1 background task" with `sleep 120`.
Answer an approval in Chat and another from the Inbox: "Needs response" clears
at once. Block the answer request in the browser's developer tools and answer
again: the prompt comes back. Claude's own terminal prompts also get a Chat
card within about a second. A dialog the user opens during a turn, such as
`/model`, leaves Claude reporting working, so after about 15 seconds the row
shows "May need input" in Needs attention until the dialog closes. Claude
reports done after the turn, so a dialog opened then leaves the row unchanged.

**Pi Smart Routing:** enable Smart Routing for the session, then send a task
from Chat or type it into the native Pi terminal. Follow a completed tool call
with a question about its result; verify the routed model and retained history.

**Pi model and effort changes:** in an existing session, select Medium, switch
to a non-reasoning model, then to a reasoning model from another family. Send
immediately from Chat and repeat from Terminal. Verify the target request uses
Medium and retains earlier conversation text. Repeat with a later effort change
while the model switch is pending; the latest choice must win. With no explicit
session effort, Pi keeps its native defaults. Component coverage:
`tests/runner/test_app_sessions_native_events_lifecycle.py::test_events_model_change_on_pi_native_enqueues_bridge_model_change`
and
`tests/harnesses/pi_native/test_pi_native_extension.py::test_input_waits_for_inbox_model_change_to_settle`.
Real-provider history compatibility requires a separate live check.

**CLI:** run `omnigent <name>` from the matrix below; add `--resume` with or
without a session ID to resume. `omnigent claude` and `omnigent codex` accept
`--project NAME` to file the new session in that project when it is created,
creating the project if none has that name; the launch directory stays the
workspace. It cannot be combined with `--resume` or the deprecated `--session`,
and it needs server 0.22.0 or later; an older server stops the launch before any write.

**Picker visibility:** open Settings → Appearance → **Show in agent pickers**.
The row summarizes what is shown ("Showing 15 of 17. Hidden: …"). Press
**Edit**, filter the checklist and uncheck an entry, or press **Show all** to
restore them. The entry drops from the New Chat, New automation and
project-default pickers. This is the user's own per-device choice, unlike "Hide
unconfigured harnesses" next to it, which only drops rows that cannot launch on
the selected host. The headless `genie` harness is listed with these native
CLIs in the pickers, but it has no terminal view and no `omnigent genie` command.

**Claude sub-agents:** from a web-launched Claude session or a locally launched
`omnigent claude` session, ask Claude to delegate through its Agent tool. Open
the linked session's Agents panel and check the child under its parent. Ask a
child to delegate again to check nested ownership; completed children remain
visible while the runner idles. Also invoke an installed skill configured with
`context: fork`, such as `/code-review`, from Chat or the native terminal.
The skill's agent and any helpers it delegates should appear in the same tree.

**Native Gemini setup:** run `omni setup` → Antigravity → Configure native agy
API key / gateway. If existing providers conflict, choose the Gemini default
before entering the harness menu. Then start a new CLI or web session.

**Approval inbox:** open Inbox in the sidebar to answer a pending permission
without opening its session. Antigravity's Chat and Inbox cards both offer
the advertised session and saved-rule choices. A closed sub-agent's or a
Claude Code sub-agent's pending approval stays visible without answer
controls in its own chat, on Cmd/Ctrl+Enter, and, with
`OMNIGENT_FEATURES=inbox_subagent_read_only`, in Inbox. In those sessions a
failed turn's error shows no **Retry** or **Resume session**, and a code block
offers no **Run in a new shell**.

**Devin questions:** start Devin from the CLI or the new-session picker and ask
it to use `ask_user_question` with selectable options. Answer in Chat or open Inbox
to answer there. Reload while a choice is pending, submit it, and confirm Devin
continues with the answer and the session no longer needs a response.

**Approval links:** open a pending permission's standalone approval link.
Claude directory requests show the exact directories in Chat, Inbox, and the
standalone page. Approve once, reject, or allow those directories for the
session; the directory choice preserves the current permission mode. The page
offers no answer for a closed or Claude Code sub-agent ("This session is
read-only."), and if it can't check the session it says so with a Retry.

**Skill contents:** Settings → Harnesses → configured harness card (or gear),
then Skills → a skill, or Plugins → a plugin → a skill. Back returns to the
list or plugin.

**Codex plugin completion:** in an existing Codex Chat session, or on the
landing page with a Codex host/workspace selected, type `$<skill-name>` and
select its namespaced suggestion. See the
[Composer recipe](./composer.md#driving-it-with-the-repro-environment).

**MCP tools:** Settings → Harnesses → configured harness card (or gear),
then MCP servers → expand a server, or Plugins → plugin → MCPs → expand.
Probes run only on expansion.

**MCP enablement:** the switch on configured Claude/Codex servers and plugin MCP
rows applies only to Omnigent launches, including new sessions and cold resumes.
It does not stop a running harness or edit the harness's configuration. Off rows
cannot expand or probe; turning a server off collapses it, and re-enabling leaves
it collapsed. Managed server names are locked across matching rows in that
harness, including plugin rows. A failed save rolls the switch back and shows the
error. Refreshing inventory updates switches on an already-open plugin page.

The server's `mcp_disabled_servers` master gate and each harness's
`mcp_disabled_servers_claude` / `mcp_disabled_servers_codex` flag must be enabled.
Older hosts without the enablement capability have no switches. For rollback,
disable the master gate or a harness flag: switches disappear for that scope,
future launches ignore its saved preferences, and running sessions remain
unchanged. Saved preferences remain available when the flags are re-enabled.

**MCP inheritance:** `mcp: {inherit: false, allow: [names]}` in the user's
`~/.omnigent/config.yaml`, optionally overridden under `harness.<id>.mcp`, makes
Claude and Codex launches restrict inherited file-configured servers to `omnigent` plus the allowlist,
apart from the plugin and unreadable-config limits below.
It needs no server flag and has no UI. Project config cannot change it. Claude
gets `allowedMcpServers` through `--settings`, and because Claude unions
allowlists across settings sources, every other inherited user, project, local
or managed `allowedMcpServers` entry (project and local files from the cwd, Git
root and linked-worktree main checkout) is mirrored into `deniedMcpServers`, as
are non-allowlisted `managed-mcp.json` and `managedMcpServers` names from
managed settings and drop-ins, which bypass Claude's allowlist. Their URLs
participate in transport-conflict detection too.
Managed-host native launches read these for the wrapper-resolved cwd and
environment (`apply_claude_launch_mcp_policy`); SDK launches use the executor cwd
and CLI env with the SDK's selected setting scopes (managed policy always
applies), and `omnigent claude` its own cwd and env (a `CLAUDE_LAUNCHER`
plugin's wrapper is not modeled).
Any inherited `serverCommand` entry, or a `serverUrl` entry when an allowlisted
server uses HTTP or SSE, raises `McpStrictModeError`: Claude 2.1.283 admits stdio
(or remote) servers only by command (or URL) once such an entry exists, even when
the URL pattern differs. The error names the settings file and affected server
without printing the URL. Host-launched Claude sessions also refuse `env` wrapper
forms whose launch environment cannot be resolved before trust seeding. Codex
gets an `enabled=false` override for every other discovered server (TOML 1.1
layers and `-c` values are read with `tomlkit`) and no relaunch without them; a
managed-layer `enabled = true` for any other server raises `McpStrictModeError`. A
strict launch whose Claude settings or Codex config layer exists but is
unreadable, or whose `-c mcp_servers` override is not a table, raises
`McpStrictModeError` naming it. Malformed Omnigent fields warn once and are
ignored per field; an unreadable or non-mapping `config.yaml` inherits. Claude 2.1.283 matches allowlisted
names against configured servers only, so strict mode always blocks Claude
plugin MCP servers. Codex plugin MCPs and macOS-managed preferences are not
discovered. Arbitrary Claude launcher scripts that change context or discard
injected settings are outside strict discovery; use direct Claude or a supported
`env` wrapper when relying on the allowlist.
A file-managed `allowManagedMcpServersOnly: true` refuses strict launch because
the invocation allowlist cannot be relied on. Claude remote, MDM and Windows
registry managed-policy sources are not inspected; this discovery covers managed
settings files and their drop-ins.

**Harness settings navigation:** Settings sidebar → Harnesses, a direct link to
`/settings/harnesses` or its harness detail pages, or the import review modal
shown once for the host desktop onboarding just connected → See more. It opens
only when the server enables the `import_review` release feature.
A session's `/mcp` panel → Go to Settings opens the harness page for that
session's host (`?host=<id>`), and keeps that host selected even when it is a
sandbox host the host pickers hide.

**Harness credential repair:** Settings → Harnesses → a needs-auth harness →
Settings. Activate either the credential card or its Reconfigure affordance;
both open the same repair flow.

**Native tmux repair:** use a host whose tmux is missing, older than 3.3, or
prints no readable version. Ready native harnesses then show **needs tmux** in
the New Chat picker and Settings → Harnesses (CLI install, update and sign-in
problems still show first). Open **Set up tmux** in Settings, or the picker's
setup action, to reach the tmux step: copy `brew install tmux` (on Linux, use
the package manager), then press **Check again**. Without Check again, the host
picks tmux up on its next periodic readiness refresh, about a minute later.
The desktop app keeps the PATH it started with, so if tmux went into a new PATH
directory, quit and reopen the app. Signing in or saving a credential on a host
without tmux continues to the same tmux step.

**Unresponsive harness CLI:** put a harness wrapper that never answers
`--version` first on the host's PATH and restart the host. Open New Chat with
that agent, then Settings → Harnesses → the **CLI did not respond** card or its
gear, then send a message in an existing session for that harness.

**Harness account sign-in and switching:** Settings → Harnesses → Codex or
Claude. Use **Sign in again** on an expired Codex card, or open the configured
harness and choose **Switch account**. For Codex, open or copy the HTTPS device
link, copy the one-time code, and wait for the countdown/poller to finish; use
Cancel to stop the host login or Try again after a terminal error. If another
Codex login is already active, the dialog resumes its status instead of starting
a second one. For Claude, confirm the sign-out and optionally enter the target
email; the dialog presents the supported login command with a shell-quoted
`--email` hint. Older hosts and servers fall back to the copyable CLI command.

**Idle reap:** finish a turn, then leave the session alone past the idle window:
a web session with its Terminal view open but untouched or its tabs closed, a
sub-agent an orchestrator dispatched and never reopened, or a CLI-launched
`omnigent <name>` whose local terminal sits without keystrokes. The Terminal
view loses the pane; the next message from Chat, the orchestrator, or the CLI
brings it back with the conversation.

**Interrupted session:** observe startup before the first message, a running
turn, and Stop separately. For an offline host use the reconnect paths in
[sessions](./sessions.md); a detached terminal has its own paths in
[terminals](./terminals.md).

**Codex side chat:** type `/side <question>` in the parent composer, send a
follow-up in the side pane, then close its tab. The parent conversation stays
separate. See [sessions](./sessions.md) for all side-chat entry points.

**Codex async question:** in Default mode, ask Codex to call
`request_user_input_async` and keep working. The cards follow the Codex TUI's
queued questions (shift+← in the terminal): one card per question, its options
plus a free-text "Other" row, and the composer stays usable. Answer a card in
Chat or Inbox: the answer is sent as an ordinary message in the TUI picker's
reply format, which steers Codex's current turn, and the transcript shows it as
the TUI does (`↪ Re: <question>` above the answer). So does an answer picked
in the TUI. A card closes when its question is answered there or in the card,
when any other user message is sent from either side, on Cancel (Codex keeps
working, like the TUI's skip), or when the turn ends. Cancel does not clear the
question in the terminal. If the answer can't be sent, a notice asks the user
to answer in the terminal. An open question is not restored after the
forwarder reconnects.

**Matrix.** "Mock" means the verification instance can drive the harness with
the mock model; the others need their real CLI and vendor credentials. Test
columns name one journey test per harness; "—" means none exists yet.

| Harness | CLI | Mock | Chat render test | Other journey test | Dev skill |
|---|---|---|---|---|---|
| `antigravity-native` | `omnigent antigravity` or `omnigent agy` | no | — | tests/e2e/test_antigravity_native_isolated_hooks_e2e.py::test_dispatched_agy_session_loads_user_hooks | [antigravity-native-e2e-dev](../.claude/skills/antigravity-native-e2e-dev/SKILL.md) |
| `claude-native` | `omnigent claude` | yes | tests/e2e_ui/messages/test_native_claude_render_parity.py::test_native_claude_message_render_parity | tests/e2e/test_claude_native_cli_resume_e2e.py::test_claude_native_cli_resume_restores_history | — |
| `codex-native` | `omnigent codex` | yes | tests/e2e_ui/messages/test_native_codex_render_parity.py::test_native_codex_message_render_parity | tests/e2e/test_codex_native_cli_resume_e2e.py::test_codex_native_cli_resume_restores_history | — |
| `cursor-native` | `omnigent cursor` | no | tests/e2e_ui/messages/test_native_cursor_render_parity.py::test_native_cursor_message_render_parity | tests/e2e/test_cursor_native_cli_e2e.py::test_cursor_native_cli_smoke | — |
| `devin-native` | `omnigent devin` | no | — | tests/e2e_ui/chat/test_devin_native_picker.py::test_devin_picker_offers_its_own_models_and_effort | — |
| `genie` | — (headless; no `omnigent genie` command) | no | — | — | — |
| `goose-native` | `omnigent goose` | no | tests/e2e_ui/messages/test_native_goose_render_parity.py::test_native_goose_message_render_parity | tests/e2e/test_goose_native_cli_e2e.py::test_goose_native_cli_smoke | — |
| `hermes-native` | `omnigent hermes` | no | tests/e2e_ui/messages/test_native_hermes_render_parity.py::test_native_hermes_message_render_parity | tests/e2e/test_hermes_native_policy_hook_path_e2e.py::test_hermes_native_policy_hook_path_lets_the_tool_run | — |
| `kimi-native` | `omnigent kimi` | no | — | tests/e2e/test_kimi_native_steering_e2e.py::test_midturn_steer_is_applied_not_queued | — |
| `kiro-native` | `omnigent kiro` | no | tests/e2e_ui/messages/test_native_kiro_render_parity.py::test_native_kiro_message_render_parity | tests/e2e/test_kiro_native_cli_e2e.py::test_kiro_native_cli_smoke | — |
| `opencode-native` | `omnigent opencode` | no | — | tests/e2e/test_host_opencode_native_mock_e2e.py::test_reply_reaches_the_bound_mock_and_renders_once | — |
| `pi-native` | `omnigent pi` | no | — | tests/e2e/test_pi_native_send_now_steer_e2e.py::test_pi_native_send_now_steers_into_active_turn | [pi-native-e2e-dev](../.claude/skills/pi-native-e2e-dev/SKILL.md) |
| `qwen-native` | `omnigent qwen` | no | — | tests/e2e/test_qwen_native_subagent_wake_e2e.py::test_qwen_native_subagent_completion_wakes_parent | — |

## Driving it with the repro environment

Preconditions: a running instance (`verify-env start`, then `verify-env
doctor`) and the built web UI. Only Claude and Codex are configured with the
mock model there. For any other harness, install its CLI, sign in with a test
account, and run its tests with plain `uv run pytest` instead, or follow its dev
skill when one is linked above.

Claude Code also reads machine-wide managed settings outside `CLAUDE_CONFIG_DIR`.
Native Claude mock fixtures reject a managed `ANTHROPIC_BASE_URL` pointing away
from the mock before creating the session, including in workflow-owned runs.
For a journey that needs scripted replies, this is a blocked prerequisite, not
a skipped or passing acceptance check. Use a clean container or CI runner
without that override; do not edit machine policy. A journey that only needs
some reply (such as `idle-reap`) can run live through the managed gateway
instead: remove the instance's mock Claude provider (`repro-claude` in
`$VERIFY_ENV/config/config.yaml`) so the session uses the managed credential,
and label the evidence live with the model the pane shows.
The render-parity journey additionally requires each web and terminal prompt
marker to reach the mock under the configured model. A rendered reply or a
background request alone is not routing evidence.

Apply the shared [harness acceptance checklist](./harness-acceptance.md) to
affected harnesses and entry points. The matrix above locates existing tests;
it is not a coverage verdict. Use the existing harness bench where applicable
and record each harness's missing or blocked checks, not just its passing ones.

```sh
verify-env run -- python -m pytest <test> --ui-skip-build --video=on \
  --output="$VERIFY_EVIDENCE/native-harnesses"
```

**`gateway-attribution` (own environment):** run
`uv run --no-sync pytest tests/e2e/test_gateway_attribution_headers_e2e.py --reruns 0 -v`.
The recorder requires real CLIs, uses synthetic credentials and scripted local
model responses, and checks one copy of each header on actual prompt requests.
It covers Codex and native Claude Code for desktop, web, iOS, Android and CLI
launch metadata, plus Claude SDK and the Pi/OpenCode writers. Missing binaries
or machine policy that would redirect requests are explicit skips. On Linux,
use a disposable mount namespace with empty `/etc/codex` and `/etc/claude-code`
to test ordinary configuration without changing the host's mandatory policy.
Claude mandatory settings can still replace its header block or destination;
that policy case requires gateway support for `x-client-app: omnigent` or a
managed-policy update. Source persistence and launch isolation are checked by
`tests/server/routes/test_sessions_crud.py::test_creating_client_surface_survives_create_child_and_fork`,
`tests/runner/test_app_sessions_native_workflow_init.py::test_create_session_envelope_is_single_flight_and_skips_metadata_callbacks`,
and `tests/runner/test_resource_registry.py::test_terminal_resource_role_is_private_and_cleared_on_close`.
These process/configuration checks do not launch the desktop or mobile shells.

**Pi Smart Routing (own environment):**
`tests/e2e/test_pi_native_smart_routing.py::test_pi_native_smart_routing_applies_pick`
starts the real CLI/server/runner/Pi with scripted routing and model replies.
It covers composer API and session-owned TUI input, verifies the actual served
model, then checks the follow-up request retains the tool result and first answer.
Each composer/TUI prompt must appear exactly once in persisted user history.
Run with a real Pi CLI on PATH and retries disabled. Composer API evidence
does not cover browser clicks; scripted routing does not establish live judge
quality. Broader Smart Routing journeys remain outside this Pi-specific recipe.

**Claude subscription authentication (`launch-cli`, `launch-web`):** with a
valid Claude login and an explicit subscription provider, start `omnigent claude`
and a new Claude session from the web picker. Even when the host inherits
`ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`, `/status` should show the login.
Restart existing hosts and terminals to pick up the change. Claude-configured
gateways and cloud transports continue to own their authentication.
`tests/harnesses/claude_native/test_claude_native.py::test_resolve_native_claude_config_subscription_uses_cli_login`
checks CLI child-process credentials;
`tests/runner/test_app_sessions_native_terminals_autocreate.py::test_auto_create_claude_terminal_subscription_ignores_inherited_api_credentials`
checks the hosted launch specification. These use synthetic credentials and do
not prove live sign-in or artifact publishing.

**Launch settings (own environment):** connect a host with Claude/Codex
configured, and put a command and two args under
`harness.claude-native` / `harness.codex-native` in its `~/.omnigent/config.yaml`.
Open each harness through both its gear and card → Settings. Check one Startup
configuration block with Command, Environment, and Arguments, plus source and
credential. Repeat with `command: /usr/bin/env`
and args containing environment assignments before the wrapped command. Check
full override values, empty values, inheritance and `-i`/`-u` behavior. Values
must appear only once; no Configured invocation panel. Unknown env options must
keep the raw Command and Arguments and show an interpretation warning.
These are host defaults, not a running session's full command or environment.
Select a second host on the
grid and repeat. An older host shows an update message; an older server hides
the extra fields. Resolver and raw-tunnel checks:
`tests/host/test_harness_startup.py`,
`tests/server/integration/test_host_tunnel_route.py::test_startup_http_through_real_tunnel`.

**Native agy gateways (own environment):** `omni setup` → Antigravity →
Configure native agy API key / gateway → Add a credential offers a native Gemini
URL/key or a local Databricks profile. The gateway must speak native Gemini;
OpenAI Responses and Chat Completions endpoints are not supported.
`tests/e2e_ui/shells/test_antigravity_gateway_setup.py` owns fresh daemon/host
processes and a fake Gemini upstream. With agy and tmux installed, run
`OMNIGENT_E2E_ANTIGRAVITY=mock uv run pytest tests/e2e_ui/shells/test_antigravity_gateway_setup.py --ui-skip-build`.
The journeys check setup, file tools, reload/recall, process resume without
duplicate history, and browser repair guidance. They use simulated upstreams;
live external-gateway compatibility remains unverified. See [the gateway
guide](../docs/native-agy-gateways.md) for live smoke steps.
The reader/server replay regression is
`tests/server/integration/test_sessions_external_item_idempotency.py::test_agy_reader_restart_preserves_messages_and_tool_pairs`.

**`claude-managed-mcp-relay`, both Claude native launch paths:** the launch
environment and the entry check are covered by
`tests/harnesses/claude_native/test_claude_native.py::test_claude_terminal_request_omits_mcp_flags_under_managed_mcp_config`
(`omnigent claude`),
`tests/runner/test_app_sessions_native_terminals_autocreate.py::test_auto_create_claude_terminal_points_a_managed_relay_entry_at_its_bridge`
(web launch) and
`tests/harnesses/claude_native/test_claude_native.py::test_managed_relay_entry_must_launch_serve_mcp_for_the_session_bridge`.
No browser test drives a native session under a managed file. Manually, in a
disposable container or VM where Claude Code's managed directory
(`/etc/claude-code` on Linux, `/Library/Application Support/ClaudeCode` on
macOS) is writable, deploy the documented entry, start a session from each
surface, and expect `claude mcp list` in its terminal to report `omnigent`
connected and an Omnigent tool call such as `sys_session_get_info` to
succeed. With the entry removed, expect each launch to succeed without
`mcp__omnigent__*` tools, and the launching process (the runner for web, the
`omnigent claude` process locally) to log that the relay entry is missing.
Remove the file afterwards.

Cross-harness journeys:

- **`working-status`, Claude (component and real-process checks):** run with
  plain `uv run --no-sync pytest`, `--reruns 0 -n 0`:
  `tests/runner/test_resource_registry.py::test_claude_program_status_real_launch_and_fallback`,
  `tests/runner/test_resource_registry.py::test_program_status_respects_flag_and_claude_role`,
  `tests/runner/test_resource_registry.py::test_queued_turn_republishes_running_after_stop`,
  `tests/runner/test_resource_registry.py::test_failed_hook_does_not_republish_stale_running_status`,
  `tests/harnesses/claude_native/test_claude_native_program_status.py`, and
  `tests/harnesses/claude_native/test_claude_native_status_file.py`.
  The launch matrix uses a scripted protocol peer through real tmux, with and
  without the available OS sandbox. It covers OSC on, an enabled non-emitting
  peer and flag off; quiet work, blocked reasons, completion/error, child
  isolation, reconnect/forwarded-idle replay, fallback, and exit. The concurrency
  tests pause real file reads; they are not elapsed-time or live-Claude canaries.
  Legacy-file and role-gating results do not prove other vendor CLIs ran.
- **`working-status`, Claude (real CLI and browser):** requires Claude Code
  2.1.295+ for OSC. In an isolated host/runner, leave `OMNIGENT_FEATURES` unset
  to exercise the enabled default, restart and launch a fresh session. Do not set
  `CLAUDE_CODE_DISABLE_TERMINAL_TITLE`, which also suppresses program status.
  Confirm OSC negotiation and emitted Claude root state in the terminal evidence;
  flag-on alone does not prove the OSC path was exercised. Run the matrix's
  Claude render-parity test through `verify-env run` for existing-composer and
  embedded-terminal turns, final output, idle settlement and duplicate checks.
  This test does not cover quiet work, interruption or the new-session composer.
  For each remaining entry point above, hold a harmless tool operation open
  beyond the pane idle threshold, observe working with the viewer closed, then
  open/reopen it and reload. Trigger a permission/question prompt and confirm
  the blocked explanation points to the input surface; answer and finish.
  Separately interrupt active work and complete a follow-up; queue a follow-up
  across completion and check it runs once. Compare Chat with the session REST
  status and keep a recording plus terminal transcript. Restart the isolated
  runner and repeat with `OMNIGENT_FEATURES=-claude_osc_status` (the kill
  switch), and separately with a pre-2.1.295 CLI under the default. Record each version, gate, sandbox and surface separately.
  Machine-managed Claude provider settings can prevent the scripted endpoint
  from being used: report that blocker or use an isolated test container.
  Do not change machine policy to obtain a passing run.
- **`working-status`, sidebar status rules (component and server checks):**
  each rule above has regression tests. They use scripted Claude status files
  and a scripted Codex app-server, not the real CLIs.
  - Claude background shell:
    `tests/harnesses/claude_native/test_claude_native_status_file.py::test_background_signal_follows_shell_and_idle_only`,
    `tests/runner/test_session_resources.py::test_background_shell_reports_reach_the_server_as_session_events`
    and
    `tests/server/integration/test_sessions_endpoints.py::test_external_background_work_sets_sidebar_flag_without_status_edge`.
  - Claude Chat Ctrl+B and ⌘K "Run in background", with the real CLI and a
    scripted model:
    `tests/e2e_ui/chat/test_native_claude_run_in_background.py::test_running_command_moves_to_background_from_chat`;
    the control's routing and outcomes:
    `tests/server/integration/test_sessions_run_in_background.py`.
  - Claude terminal-only prompt:
    `tests/server/test_session_live_state.py::test_status_edges_set_and_clear_the_parked_reason`.
  - Claude sign-in block:
    `tests/harnesses/claude_native/test_claude_native_program_status.py::test_auth_block_is_a_failed_turn_while_a_prompt_block_is_work`.
  - Codex goal and its limits:
    `tests/harnesses/codex_native/forwarder/test_background_work.py::test_active_goal_keeps_the_session_working_until_it_ends`
    and
    `tests/harnesses/codex_native/forwarder/test_background_work.py::test_goal_stopped_by_a_limit_fails_the_session_once`.
  - Codex background terminal, in the sidebar and the composer:
    `tests/harnesses/codex_native/forwarder/test_background_work.py::test_running_background_terminal_keeps_the_session_working_after_its_turn`
    and
    `tests/server/integration/test_sessions_endpoints.py::test_external_background_work_lists_tasks_for_the_composer`.
  - Codex system error:
    `tests/harnesses/codex_native/forwarder/test_turn_errors.py::test_system_error_fails_a_thread_no_turn_is_running`
    and
    `tests/harnesses/codex_native/forwarder/test_turn_errors.py::test_system_error_during_a_turn_waits_for_the_turn_outcome`.
  - How each state shows in the sidebar, and answering a prompt: from `web`,
    `pnpm exec vitest run src/hooks/useSessionState.test.ts src/shell/sidebarNav.test.ts src/hooks/useSidebarWorkingIds.test.ts src/components/SessionStateBadge.test.tsx src/lib/localElicitationResolutions.test.ts src/hooks/useSidebarData.test.tsx src/pages/InboxPage.test.tsx`.
- **`working-status`, browser presentation only:** the existing
  `tests/e2e_ui/chat/test_blocked_dialog_terminal_routing.py::test_chat_blocked_on_terminal_dialog_routes_user_to_terminal`
  injects a status event through the real server to check the blocked hint.
  It does not launch Claude or verify OSC production. Shared terminal launch
  and cleanup checks, including Codex-role and auxiliary-shell controls, are
  in [Terminals](./terminals.md); they do not establish full harness acceptance.

- **`steer`, Claude questions in a narrow terminal:**
  `tests/harnesses/claude_native/test_claude_native_copy_mode.py::test_question_with_a_footer_word_split_by_tmux_keeps_waiting`
  uses real tmux and a stand-in question picker. Chat input and settings leave
  the question open when wrapping splits a footer word; an explicit terminal
  answer releases the composer for one message. Manually, narrow Claude's
  terminal while a question is pending, send an unrelated Chat message, then
  answer the question and verify that the held message arrives once.

- **Antigravity permission choices (Chat and Inbox):**
  `tests/e2e_ui/approvals/test_agy_permission_full_prompt.py::test_agy_permission_persist_request_round_trip`
  uses a recorded permission prompt and the real server to check both choices
  on both surfaces. Chat records the choice as requested, since Antigravity
  does not confirm rule persistence. This does not run a live Antigravity
  terminal or prove that a rule is saved. Saved rules belong to the current
  Omnigent session; new sessions have separate settings.

- **`launch-cli` and `launch-web`, Pi CLI compatibility (own environment):**
  `tests/e2e/test_pi_native_cli_version_floor_e2e.py::test_real_pi_cli_version_floor`
  runs real unsupported and supported npm Pi installations through `omnigent pi`
  and the server's native-terminal launch endpoint. Set
  `OMNIGENT_E2E_PI_OLD_BINARY` and `OMNIGENT_E2E_PI_CURRENT_BINARY` to their
  executable paths. The old release must report its version and upgrade command
  before a terminal starts. The supported release must answer terminal and API
  input through the real Pi process; only model replies are scripted locally.
  Each case owns its stack and saves terminal recordings plus API evidence.
- **`agent-instructions`, Pi native (own environment):**
  `tests/e2e/test_pi_native_cold_resume_model_rewrite_e2e.py::test_cold_resume_preserves_model_and_prompt_settings`
  uploads a spec with a bundled instruction file through a real server, host,
  runner and Pi terminal. A test-owned extension reads the real system prompt
  at the first turn after launch/resume with append, replacement/no-context and
  untrusted-project settings, then aborts before calling the provider.
  Authored instructions remain once. Default append mode keeps the project's
  APPEND_SYSTEM.md at launch and falls back to the active global file on restart
  after the project file is removed; no explicit append arguments are supplied.
  These test-owned workspaces explicitly opt in with `--approve`; the
  `--no-approve` case keeps the global file and excludes the project file.
  Context follows its setting, and replacement excludes built-in/SYSTEM.md and
  APPEND_SYSTEM.md prompts while preserving explicit user append input at launch
  and resume. The selected model survives. No model call is made.
  Run with the CI-pinned Pi executable:

  ```sh
  OMNIGENT_PI_PATH=/path/to/pi uv run --no-sync pytest tests/e2e/test_pi_native_cold_resume_model_rewrite_e2e.py --reruns 0 -q
  ```

  Explicit append inputs, trust overrides, missing files and replacement
  precedence and inaccessible directories are covered by
  `tests/runner/test_app_sessions_native_terminals_autocreate.py::test_native_pi_preserves_append_discovery`.
  Raw/resolved/absent specs and repeated user additions are covered by
  `tests/runner/test_app_sessions_native_terminals_autocreate.py::test_auto_create_pi_terminal_launches_required_terminal`.
  `tests/e2e/test_pi_native_fork_parallel_tool_results_e2e.py::test_pi_native_fork_rebuild_keeps_parallel_tool_results_adjacent`
  checks authored instructions in actual scripted-provider requests before and
  after a real Pi fork with tool history. These checks do not prove browser
  launch, OS sandbox access or live-model adherence to the instructions.
- **`agent-instructions`, Antigravity native:** startup text is composed by the
  shared native instruction helper and written as an always-on rule under the
  session's isolated `config/rules/omnigent_instructions.md`. Existing user rules
  remain alongside it. Automatic launch, terminal re-creation and the CLI
  fallback resolve the session's agent before composing the rule.
  If a named child is unavailable, automatic launch and terminal re-creation
  retain the shared resolver's parent-agent fallback; the CLI uses framework
  guidance only. Existing fallback behavior is preserved in each path.
  CLI instruction loading is best effort: fetch or corrupt-bundle failures warn
  and use framework guidance. The runner's added fallback handles transient
  instruction fetch failures. Relay initialization still requires a resolved
  session bundle, so a persistent outage can prevent terminal creation.
  For automatic launch and terminal re-creation, authorization and startup-policy
  rejections remain launch failures. CLI instruction retrieval is separate from
  authorization for its subsequent terminal request.
  `tests/runner/test_app_native_startup_instructions.py::test_antigravity_startup_rule_is_ready_before_terminal_launch`
  checks authored instructions, image guidance and memory before a mocked
  terminal boundary, for fresh and resumed sessions.
  `tests/harnesses/antigravity_native/test_antigravity_native.py::test_cli_fallback_delivers_effective_session_startup_instructions`
  covers the CLI fallback, child-agent selection, missing children and missing
  legacy bundles.
  These component checks do not prove a native CLI consumed the rule.
- **`agent-instructions`, Codex minimal config:**
  `tests/harnesses/codex_native/app_server/test_mcp_config.py::test_cold_start_minimal_config_preserves_explicit_profile_mcps`
  checks the codex-native private home for the runner-wide and per-agent
  requests: no ambient MCP servers, `AGENTS.md`, rules or user hooks, while
  selected-profile MCP servers and Omnigent's hooks remain.
  `tests/inner/test_codex_hooks_generation.py::test_minimal_config_routing_session_omits_user_hooks`
  and `tests/runtime/test_provider_spawn_env.py::test_codex_spec_tool_switches_reach_ordinary_spawn_env`
  cover the Codex SDK hooks file and spawn environment. These do not run a live
  Codex terminal or model.
- **`long-term-memory`, Claude, Codex, Pi and Antigravity native:** start the instance's
  server with `OMNIGENT_FEATURES=memory`. The shared startup composer used by
  these launches is covered by
  `tests/runner/test_app_native_startup_instructions.py::test_startup_instructions_join_stable_text_notes_and_memory_in_order`
  and, with memory off,
  `tests/runner/test_app_native_startup_instructions.py::test_startup_instructions_without_memory_are_unchanged`.
  `tests/runner/test_app_sessions_native_terminals_autocreate.py::test_auto_create_pi_terminal_launches_required_terminal`
  checks that the Pi launch passes the note through.
  `tests/runner/test_memory_guidance.py::test_saved_memories_are_listed_as_quoted_data_not_as_instructions`,
  `tests/runner/test_memory_guidance.py::test_the_sessions_project_comes_first_then_the_user_and_feedback`
  and `tests/runner/test_memory_guidance.py::test_without_search_the_guidance_never_mentions_memory_search`
  cover the note's content.
  `tests/runner/test_app_sessions_native_terminals_autocreate.py::test_auto_create_claude_terminal_turns_its_own_memory_off_with_omnigent_memory`
  covers Claude Code launching with its own auto memory off.
  `tests/runner/test_runner_entry.py::test_runner_offers_memory_tools_only_when_the_server_says_memory_is_available`,
  `tests/runner/test_memory_tool_dispatch.py::test_without_backend_search_memory_search_is_neither_offered_nor_proxied`
  and `tests/server/integration/test_memory_routes.py::test_by_default_the_routes_and_the_capability_are_off`
  cover the tools following the server's memory and search settings.
  `tests/server/integration/test_managed_memory_settings.py` covers opt-out in
  running sessions and on native launches.
  `tests/server/integration/test_memory_routes.py::test_native_launch_refreshes_preference_and_preserves_inherited_native_memory`
  checks launch preference refresh against the real app. The component tests in
  `web/src/pages/settings/ManagedMemorySettingsGroup.test.tsx` cover the switch,
  pagination, search, and retrying failed deletions.
  `web/src/shell/settingsSearch/useSettingsSearchTargets.test.tsx` covers the
  Settings search entry. No test
  drives a live cross-harness recall. By hand: in a Claude Code session ask it
  to remember a preference, and confirm the entry with `GET /v1/memory/entries`.
  Then, in a new Codex session, ask about it without mentioning memory. The
  reply should name the preference after a `memory_get` call on the saved path,
  and the Codex session's startup instructions should list that path.
  Turn off **Use managed memory** in **Settings > Manage memory**. Ask the
  same session to save a different preference and check that the tool call
  fails. Reopen Settings and confirm that the switch stays off and the
  original note is still there. Turn the switch back on and retry the save.
- **`side-chat`, Codex:**
  `tests/e2e_ui/chat/test_native_codex_side_chat.py::test_native_codex_side_chat_inherits_context_and_closes_independently`
  uses a real Codex CLI/app-server and the local mock model. It verifies inherited
  model context, distinct native threads on one runner, transcript isolation,
  follow-ups that switch model and effort on the same thread, and a working
  parent after side-chat closure.
- **`codex-async-questions`:**
  `tests/harnesses/codex_native/session/test_elicitation.py` (the
  `*codex_async_question*` tests) drives the forwarder with a fake app-server
  client: one card per question, each answer sent as its own user message, a
  skipped or closed card, an older server, the notice when the answer can't be
  sent, and the cards closing on a tagged reply, any other user message, and
  the turn's end.
  `tests/server/integration/test_sessions_permission_request_hook.py::test_codex_request_user_input_decline_interrupts_only_blocking_questions`
  covers Cancel on the server. `web/src/lib/codexAsyncQuestionReply.test.ts`
  covers the `↪ Re:` transcript, `web/src/lib/blockStream.test.ts` and
  `web/src/lib/blocks.test.ts` the non-blocking card,
  `web/src/pages/ChatPage.composer.test.tsx` the composer,
  `web/src/pages/ChatPage.indicators.test.tsx` the working indicator's terminal
  guidance, and `web/src/components/chat/chatBubbleParts.test.tsx` Retry. No
  test drives a real Codex CLI, the browser, Inbox, or a child thread.
- **`harness-settings-navigation`:** run
  `web/src/components/onboarding/ImportContextModal.test.tsx` and
  `web/src/pages/SettingsPage.test.tsx`, plus
  `web/src/shell/settingsNav.test.tsx` and
  `tests/e2e_ui/onboarding/test_import_review_modal.py::test_import_modal_opens_after_onboarding`.
  Start the isolated instance without release flags. Check the Harnesses sidebar
  link and direct links to the catalog and a harness detail page. Stop it, then
  use `OMNIGENT_FEATURES=import_review verify-env start`; without that feature the
  import review modal never opens. Finish desktop onboarding (or stub the
  shell's `takeOnboardingRunner` as the E2E does), then click See more beside
  Confirm. Check that the modal closes and Harnesses opens. Open Import
  sessions and check that only session imports remain. The Harnesses sidebar
  and direct links remain available without the import-review flag. The server
  response contract is covered by
  `tests/server/integration/test_utility_endpoints.py::test_info_returns_expected_fields`.

- **`picker-curation`:** `tests/server/test_server_config.py` (parsing),
  `tests/server/test_app.py` (the `/v1/info` block and the startup warning),
  `web/src/lib/capabilities.test.ts` (probe parsing),
  the "curated New Chat picker" cases in `web/src/shell/AgentHarnessPicker.test.tsx`
  (menu shape) and the
  "picker curation" cases in `web/src/shell/NewChatDialog.test.tsx` (default
  pre-selection, remembered picks and the empty state in the real landing
  flow). Set the two keys in the server config, restart, and open New Chat.
- **`needs-auth`:**
  `web/src/pages/settings/SettingsHarnessesSection.test.tsx` covers the
  flag-gated credential warning card, its Reconfigure affordance, and full-card click.
  `tests/e2e_ui/start_session/test_harness_credential.py::test_needs_auth_harness_is_disabled_with_repair_tooltip`,
  `tests/e2e_ui/chat/test_hide_unconfigured_harnesses.py::test_hide_unconfigured_harnesses_filters_the_picker`,
  `tests/e2e_ui/chat/test_hide_unconfigured_harnesses.py::test_hide_unconfigured_hides_a_harness_missing_from_the_host_map`
- **`cli-unresponsive`:**
  `tests/onboarding/test_harness_readiness.py::test_unanswered_pi_version_probe_is_not_reported_as_outdated`,
  `tests/host/test_connect.py::test_handle_launch_does_not_ask_to_install_a_resolvable_pi_that_never_answers`,
  `tests/onboarding/test_harness_install.py::test_missing_harness_cli_lets_a_slow_kimi_through_sub_agent_dispatch`,
  and the "did not respond" cases in
  `web/src/pages/settings/SettingsHarnessesSection.test.tsx` and
  `web/src/shell/NewChatDialog.test.tsx`.
- **`model-and-effort`, Claude runtime selection (own environment):**
  `tests/e2e/test_claude_native_managed_model_switch.py::test_runner_switches_managed_glm_in_a_real_claude_terminal`
  uses real Claude catalog discovery, tmux, statusLine and the runner event
  endpoint. With the per-session options cache still cold, repeated `opus` and
  `opus[1m]` selections retain the exact launch-pinned generation and context.
  It then switches to a managed GLM picker ID and back, opens Claude's model
  picker, and confirms another switch reclaims that surface successfully.
  Run `OMNIGENT_E2E_CLAUDE_NATIVE=1 uv run --no-sync pytest tests/e2e/test_claude_native_managed_model_switch.py --reruns 0`.
  Requires Claude Code and tmux; use a clean container if machine-managed
  settings override the fixture's picker. It makes no model calls and does not
  verify browser rendering or live gateway servability.
- **`model-and-effort`, Claude browser selection and refusal (nightly):**
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_picker_repeated_pins_reach_the_real_terminal`
  proves alias picks through the gear, model pill and Ctrl+Shift+M using
  the real browser, server, owned isolated host, runner and CLI. Subsequent
  mock requests preserve the wire model's generation; native status and
  `requestedModel` retain `[1m]`, with a correlated `context-1m` request beta.
  Chat and the transcript each contain the reply once.
  `tests/e2e_ui/chat/test_claude_model_picker.py::test_claude_native_refusal_preserves_a_newer_same_model_selection`
  pauses its owned CLI to force a real unconfirmed switch; a late 503 preserves
  a newer same-value model write and its effort while the applied model stays
  unchanged. See [Composer](./composer.md) for visible outcomes and prerequisites.
  These cases do not cover live providers or a post-refusal retry.
- **`picker-entry-visibility`:**
  `web/src/shell/AgentHarnessPicker.test.tsx` covers the picker rows a hidden
  entry drops and when the picker points at Settings,
  `web/src/pages/settings/PickerVisibilitySetting.test.tsx` the Settings
  summary, checklist, **Show all** and a failed catalog load,
  `web/src/lib/pickerEntryVisibility.test.ts`
  the stored set, `web/src/lib/settingsPortability.test.ts` export and import,
  `web/src/hooks/useAvailableAgents.test.tsx` (`useAgentCatalog`) the Settings
  list's agents, and `web/src/lib/agentGrouping.test.ts` that Settings and the
  picker group an entry the same way.
- **`model-and-effort`, Pi inference bindings (component):**
  `tests/runtime/test_inference_routing.py::test_pi_single_model_policy_preserves_literal_ids_and_stays_curated`
  checks default/literal inputs and generated picker options, including a literal
  ID beginning with `omnigent/`; bare and picker-qualified unlisted IDs are rejected.
  `tests/runtime/test_inference_routing.py::test_pi_picker_preserves_models_with_colliding_ids`
  checks both picker rows when a bare ID and a prefixed literal collide. The allowed
  picker target wins; an exact literal is a fallback when that target is not allowed.
  Literal fallback requires an allowlist; decoding without one is unchanged.
  Browser acceptance is separate: select each row in the new-session composer,
  launch, and confirm Pi reports the model that row represents.
- **`model-and-effort`, Pi thinking compatibility (own environment):**
  With the CI-pinned Pi on PATH, run
  `uv run --no-sync pytest tests/e2e/omnigent/test_pi_thinking_compatibility_e2e.py --reruns 0 -q`.
  Real SDK CLI and native provider-launch/print paths send requests to the shared
  mock provider: Opus 5.5 clamps off to adaptive/low, Sonnet honors high, and
  Haiku retains off and uses budget-based thinking at high. An inference-bound
  Opus `[1m]` ID stays intact while receiving the same clamp. Catalog, dated,
  regional and vendor variants use `tests/test_pi_model_compatibility.py`.
  Known budget models override native Pi's existing adaptive default; unlisted
  models keep that default. Run `tests/e2e/test_pi_native_model_scope_e2e.py`
  for real TUI picker and effort/tool-turn regression checks with a mock provider.
  Native Pi routes `system.ai.gemini-*` through Gemini when the model-service
  listing advertises its Gemini wire, using per-model overrides under
  `omnigent-mlflow`. If discovery is unavailable, workspace and profile providers
  fall back to native Gemini, or MLflow chat without a native surface; inline chat
  gateways and inference-bound sessions keep their configured route.
  These prove process behavior, not browser controls or live serving compatibility.
- **`model-and-effort`:**
  `tests/e2e_ui/start_session/test_native_picker_cli_parity.py::test_claude_picker_omits_aliases_the_cli_picker_does_not_offer`,
  `tests/e2e_ui/start_session/test_native_picker_cli_parity.py::test_codex_picker_offers_the_clis_catalog_and_default`
  (real host API and Codex CLI, with custom/bundled catalogs and a hidden default; desktop and mobile),
  `tests/e2e_ui/start_session/test_cursor_native_prelaunch_picker.py::test_new_chat_offers_the_hosts_cursor_models_before_launch`
  (the host answers `GET /v1/hosts/{id}/harnesses/cursor-native/model-options` from `cursor-agent models`;
  a missing or signed-out CLI is a failed lookup with a reason — the cursor cases in `tests/host/test_connect.py`);
  see also [composer](./composer.md) for effort.
- **`model-and-effort`, managed sandbox before a host exists:**
  `tests/e2e_ui/start_session/test_sandbox_gateway_models_without_binding.py::test_sandbox_codex_picker_offers_gateway_models_before_a_host_exists`,
  `tests/e2e_ui/start_session/test_sandbox_model_selection.py::test_optional_gateway_preview_without_a_host`,
  `tests/e2e_ui/start_session/test_sandbox_model_selection.py::test_sandbox_harness_without_reachable_models_blocks_launch`.
  The picker offers the sandbox gateway's models for native and SDK agents with
  a Harness default row; efforts come from the listing's reasoning metadata, and
  an unavailable listing keeps Harness default launchable. An `unsupported`
  listing (the provider is certain no model can serve the harness) grays out
  the harness row and blocks launch; agent rows are never grayed out. The
  connected-host picker catalog and bound (`inference_models`) targets are
  unchanged. Databricks codex launch discovery skips models whose
  `supported_api_types` list omits `codex/v1/responses`.
- **`model-and-effort`, Codex runtime settings:**
  A model/effort update before message delivery has a 30-second RPC budget.
  If its reply is rejected or lost, the message remains unsent even if the
  settings already changed; no request is replayed automatically. The real
  loopback cases in
  `tests/inner/test_codex_native_executor.py::test_transport_failure_keeps_native_work_running`
  cover failed settings, concurrent native work and replacement ownership.
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_clamps_unsupported_effort`,
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_preserves_supported_effort`,
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_model_switch_clamps_inherited_effort`,
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_model_pick_recreates_closed_terminal`,
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_combined_model_and_reset_uses_target_default`,
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_effort_reset_survives_next_turn`.
  These own their environment: run with plain `uv run pytest`. They drive a
  real Codex TUI and REST session settings, checking the outgoing Responses
  effort, native settings, private config, and session state. Only the model
  replies are mocked; models absent from the installed CLI are skipped. Set
  `OMNIGENT_TEST_CODEX_STANDARD_MODEL` (low..xhigh), `OMNIGENT_TEST_CODEX_EXTENDED_MODEL`
  (max/ultra), and `OMNIGENT_TEST_CODEX_SWITCH_MODEL` (a different default) to
  substitute models; a configured model the installed catalog lacks fails
  instead of skipping, and replies stay on the local mock server.
  Existing-session cases also require the picker to show the applied effort
  when an unsupported request clamps back to the already active native value.
  Concurrent runner controls are covered by
  `tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_concurrent_settings_use_the_applied_model`
  (component test): an overlapping effort pick uses the newly applied model.
  `tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_effort_uses_the_applied_model_after_a_failed_mirror`
  and
  `tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_model_switch_inherits_an_effort_whose_config_write_failed`
  cover a model or effort whose private-config write failed: later updates
  still use it and retry the write until a terminal switch rewrites the config.
  Routed switches and turns read the same record
  (`tests/harnesses/codex_native/test_codex_native_hook.py::test_routed_model_switch_keeps_an_effort_whose_config_write_failed`).
- **`model-and-effort`, rejected Codex reset (server/runner integration):**
  `tests/server/integration/test_codex_effort_forward_failure.py::test_rejected_reset_returns_error_and_preserves_applied_settings`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_rejected_change_preserves_concurrent_selection_and_sibling_settings`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_rejected_change_keeps_an_effort_the_terminal_reported_meanwhile`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_rejected_change_restores_an_effort_the_terminal_reported_before_saving`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_refusal_after_the_runner_re_tunnelled_keeps_the_new_replicas_selection`,
  `tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_reset_without_a_current_model_is_rejected_before_connecting`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_successful_update_mirrors_unchanged_native_effort_without_notification`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_combined_model_and_effort_uses_target_model_capabilities`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_legacy_server_split_reset_uses_the_previous_model_default`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_legacy_combined_reset_failure_preserves_the_applied_model`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_forwarder_recovers_a_failed_immediate_effort_mirror`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_offline_or_silent_effort_change_is_saved_for_resume`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_overlapping_refused_changes_restore_the_applied_effort`,
  `tests/runner/test_app_sessions_native_workflow_messages.py::test_refused_codex_startup_effort_follows_the_server_rollback_contract`,
  `tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_settings_update_times_out_and_releases_the_lock`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_legacy_runner_refusal_keeps_the_effort_it_cached`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_unconfirmed_effort_update_is_kept_for_the_next_turn`,
  `tests/server/integration/test_codex_effort_forward_failure.py::test_lost_combined_change_restores_the_model_and_effort`.
  Run with plain `uv run pytest`. Both HTTP apps and persistence are real;
  Codex RPC failures inject missing defaults and discovery timeouts. A refused
  reset returns an error and preserves applied settings and concurrent edits:
  a save or terminal report after the change stays, and one before it is restored;
  a replica the runner has re-tunnelled away from re-addresses instead of rolling back;
  overlapping refused changes end on the last applied setting. Offline and
  silent explicit efforts are applied on resume; a saved Default is stored, but
  resume keeps the private config's effort.
  A combined model/effort PATCH uses the target model's capabilities. Older
  runners apply the model first and then the effort; if that second step
  fails, the error preserves the model already applied. A failed immediate
  mirror is retried when the forwarder next reads the private config.
  Target-model Default requires both the updated server and the updated runner.
  An older server resets the previous model first, even with an updated runner;
  its default is then inherited if the target supports it. On older servers,
  switch models first and select Default as a separate action afterward.
  On a connected runner, live settings recreate an idle-reaped Codex pane and
  wait up to 15 seconds for startup to publish its bridge. An unloaded saved
  thread is resumed once before retrying a rejected update. Overlapping picks
  retain their apply order, including while recovery is in progress
  (`tests/server/integration/test_codex_model_change_after_idle_reap.py`).
  A refused connection to an owned backend whose process has exited replaces
  that exact launch once within the same readiness budget, then confirms the
  settings RPC. A replacement backend, live process, authentication refusal,
  or failure after sending settings is not replayed.
  Failed startup or resume returns a retryable 503 and retains the previous
  selection; fully offline and silent saves remain deferred.
  An older server keeps such a refused change, so the updated runner applies it
  on the next turn; an older runner keeps it itself, so the updated server keeps
  it too. A hung connect fails after five seconds; a hung update is unconfirmed,
  so an effort or combined model/effort change is kept for the next turn instead
  of rolled back. A combined change that never reaches the runner restores both.
  An older server gets no early timeout; it waits for Codex as before
  (`tests/runner/test_app_sessions_native_events_lifecycle.py::test_codex_native_late_settings_ack_still_reaches_an_older_server`).
- **`approvals`:**
  `tests/e2e_ui/approvals/test_native_edit_tools_approval_card.py::test_native_file_edit_tools_require_approval_card`
- **`questions` (`claude-native`):**
  `tests/e2e_ui/approvals/test_native_claude_question.py::test_native_question_reaches_chat_and_returns_to_claude`
  sends from both chat and the embedded terminal, answers the web form, and
  separately injects the server's empty-200 timeout response to check the
  chat-text fallback.
- **`approvals`, Claude directory access:**
  `tests/e2e_ui/approvals/test_claude_permission_auto_mode.py::test_permission_card_grants_directories_without_changing_auto_mode`
  checks Chat (including reload), Inbox, and standalone approval links against
  a real server and browser. It supplies a synthetic native permission hook,
  verifies both directory spellings are visible, and checks the returned
  session grant preserves the offered scope without changing Auto mode.
  To verify Claude itself, start it in a disposable home directory with a
  worktree symlink pointing outside that home, request two edits in that
  worktree, and approve directory access on the first prompt. The second edit
  in the granted directory should proceed with Auto still enabled.
- **`approvals`, Kiro delivery and manual retry:**
  `tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_manual_retry`
  (own environment, real browser/server/runner/tmux, fake Kiro) drops the first
  Enter and checks the five-second wait, refresh recovery, and one explicit retry
  from chat, Inbox, and the standalone approval page. The chat journey switches
  to a mobile viewport to check and click Retry. Inbox and standalone journeys
  hold the initial POST response open through Retry, then fail that old response;
  the newer attempt must remain authoritative. It also checks rejection and answering through the existing terminal view toggle. Two
  identical commands have distinct request IDs; only the first may be answered.
  Write variants use Kiro's full-path heading and diff preview, covering approval
  and rejection with a second same-basename file left pending.
  `tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_retry_recovers_after_reporting_outage`
  pauses the owned runner after a lost Enter, waits through the real 30-second
  cleanup, then resumes it. Already-open Chat, standalone approval, and Inbox
  restore Retry without reloading; no second Enter occurs until the user retries.
  `tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_late_confirmation_removes_retry`
  delays input consumption with real elapsed time and checks that late
  confirmation removes Retry without sending another Enter, including when the
  browser disconnects before confirmation and then reconnects.
  `tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_two_tabs_cannot_repeat_an_old_retry`
  checks simultaneous retries from chat and a standalone tab, rejection of a
  stale retry after another attempt, and recovery after refreshing the stale tab.
  `tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_legacy_server_does_not_repeat_enter`
  runs the current runner with an older server checkout named by
  `OMNIGENT_E2E_KIRO_LEGACY_SERVER_CHECKOUT`. With a nine-second input delay,
  one approval must send just one Enter; the next identical request stays
  unanswered. The fixture uses the current built SPA and logs the server's
  import path. Without the older checkout, this mixed-version case is skipped.
  After building the current SPA, reproduce with the pre-retry server `511135bc4`:

  ```sh
  git worktree add --detach ../omnigent-kiro-legacy-511135bc4 511135bc4
  OMNIGENT_E2E_KIRO_LEGACY_SERVER_CHECKOUT="$(cd ../omnigent-kiro-legacy-511135bc4 && pwd)" \
    uv run --no-sync pytest \
    tests/e2e_ui/messages/test_kiro_permission_retry.py::test_kiro_legacy_server_does_not_repeat_enter \
    --headed --ui-skip-build
  ```

  Child-session routing uses the shared approval card; server ownership and
  receipt races, abandoned-hook cleanup, and legacy verdict replay are covered by
  `tests/server/integration/test_kiro_permission_delivery.py`.
  These tests do not verify a signed-in vendor Kiro CLI.
- **`resume`, Pi full runner restart (own environment):**
  `tests/e2e/test_native_resume_provider_e2e.py::test_connected_native_resume_routes_to_configured_provider`
  checks changed, unchanged and pinned providers with the real Pi CLI, server,
  runner and native terminal. After runner cleanup deletes local bridge files,
  stored own-session usage restores the baseline; Chat and TUI turns advance
  input tokens 1,000 → 1,100 → 1,200 and retain history/model. Provider replies
  and usage are scripted. This is not live billing or browser-rendering proof.
- **`resume`, Pi process relaunch with a surviving runner (own environment):**
  `tests/e2e/test_native_resume_provider_e2e.py::test_connected_native_resume_routes_to_configured_provider`
  includes a Pi-only process-relaunch case. Keep the runner and bridge directory,
  relaunch the session-owned Pi pane, then send through Chat and the native
  terminal. Check retained history and cumulative input usage 1,000 → 1,100 →
  1,200. The provider replies and usage are scripted; this does not prove live
  billing or recovery after the runner deletes the bridge directory.
- **`resume`, Pi compaction → restart → continuation → fork (own environment):**
  `tests/e2e/test_pi_native_fork_parallel_tool_results_e2e.py::test_pi_native_compacted_restart_then_fork`
  runs parallel file reads and two actual Pi compactions through the API, then
  replaces the native Pi process. Separate cases keep the runner, abruptly
  replace the runner while its idle native pane is still alive, or remove native
  history before relaunch. Preserved files retain their checkpoint. Missing-file
  reconstruction and forks restore the shared compaction snapshot: Pi's summary,
  retained tool-call/result pairs and subsequent turns, stored text-only, like
  live forwarding, in the item shapes other harnesses replay. The parent
  transcript stays unchanged; resume keeps its native identity and forks mint
  one.
  Incomplete or unsupported snapshots use a meaningful summary and preserve turns
  after its recorded boundary, including turns before the checkpoint itself.
  If that boundary is unavailable, or only a compaction notice is available
  (such as an opaque Codex or Claude hook checkpoint), keep the full history.
  A scripted provider enforces the same 16,384 serialized-message-byte limit from
  the first request. Continuation, reconstruction and fork must fit it without
  resurrecting summarized reads or duplicating retained tools/replies.
  Artifacts include full provider payloads, server transcripts, native JSONL and
  genuine tmux text captures. This tests a bounded synthetic capacity limit,
  not vendor token limits or model recall. The retention setting is deliberately
  small; large production histories remain unvalidated. Older sessions compacted
  before checkpoint persistence have no server snapshot until another compaction;
  losing their native files still requires full-transcript reconstruction.
  There is no startup backfill. Live gateways, browser controls, sandboxing,
  automatic-compaction triggering and active-turn loss are not covered here.
- **`resume`, Pi user setup (own environment):**
  `tests/e2e/test_pi_native_cold_resume_model_rewrite_e2e.py` drives native startup
  and process resume through the server/host/runner. User skills/extensions and
  relative settings must survive relocation of the agent root, including a
  relative custom root. Existing context/prompt opt-outs remain independent.
  This is not Claude marketplace or Managed deployment coverage.
- **`auth-recovery`, Pi token commands (component/process boundaries):**
  With a positive configured auth refresh interval, warm and renew tokens in the
  session workspace, even when the runner starts elsewhere. Relative token files
  must keep working after renewal. Discard caches created in another directory
  or before directory tracking was added.
  `tests/runner/test_app_pi_native_model.py::test_auto_create_pi_terminal_threads_spec_model_into_models_json`
  drives startup and renewal with real helpers and a stubbed terminal launcher;
  `tests/harnesses/pi_native/test_pi_native_auth_refresh.py` covers cache rejection,
  failed refreshes and cleanup. These checks do not establish browser, sandbox
  or live-gateway acceptance.
- **`resume`, Pi cost reporting (component boundaries):**
  `tests/harnesses/pi_native/test_pi_native_extension.py` exercises Pi-reported
  dollars, duplicate callbacks, local/server restart baselines and missing pricing.
  `tests/server/routes/test_sessions_usage_loading.py` checks the real HTTP
  snapshot-to-runner handoff, excluding child-session cost. An incomplete or
  older reporter keeps server pricing; its last display subtotal is not a complete
  cost baseline. Check the session cost before and after a resumed turn; provider
  pricing must be available to compare dollars. These tests do not prove live billing.
- **`resume`, bare picker scoped to this host:**
  `tests/e2e/test_native_resume_picker_cross_host_e2e.py::test_bare_resume_picker_excludes_other_hosts_sessions`
- **`approvals`, Pi extension dialogs:**
  `tests/e2e/test_pi_extension_ui_round_trip.py::test_real_pi_dialog_answers_and_continues`
  runs real SDK and native Pi through an isolated server/runner with a scripted
  provider, sandbox disabled: all four dialog types, confirmation decline,
  literal editor text, editor rejection and later-turn history. Native Pi first
  asks in Chat to trust the workspace; that answer resolves Pi's own startup
  trust picker before the project extension loads. Pending cards
  and the API sidebar count must clear after answers and native cancellation
  (after the reconnect grace period).
  `tests/e2e_ui/approvals/test_pi_extension_ui.py` checks confirmation layout
  and editable prefill, exact multiline submission and sidebar badge cleanup
  through Chat using injected hooks. Empty/whitespace editor answers and
  select/input matrices stay in component tests. Older servers use native TUI
  dialogs on 404/405; supported servers deliver dialogs through the web only.
  Read-only callers cannot publish cards. Native timeouts are capped at the
  server limit, and cancelled waits stop re-parking (server/JS regressions).
  For a manual check, edit the prefill, cancel a subsequent editor, and send a
  follow-up. Keep the service running while checking that the card and sidebar
  “Needs response” badge settle.
  Known gaps: native cancellation → browser sidebar settlement, select/input
  cancellation through real Pi, active SDK interruption, Inbox/standalone
  approvals, mobile, sandbox and Managed acceptance.
  These scenarios own their isolated environments:

  ```sh
  uv run --no-sync pytest tests/e2e/test_pi_extension_ui_round_trip.py --reruns 0 -q
  uv run --no-sync pytest tests/e2e_ui/approvals/test_pi_extension_ui.py --ui-skip-build --video=on --screenshot=on --reruns 0 -q
  pnpm --filter web test src/components/blocks/ApprovalCard.test.tsx
  ```

- **`devin-questions`:**
  `tests/e2e_ui/approvals/test_ask_user_question.py::test_devin_question_hook_round_trip_survives_reload`
  runs the real native hook subprocess with a recorded question shape through
  the server and browser. Chat and Inbox each restore a pending question after
  reload, submit the answer in Devin's native input shape, and clear the pending
  count and sidebar badge. This uses no Devin CLI or live model; a live native
  session must additionally confirm that the tool consumes the answer and
  continues. Custom and multiple selections belong in the hook's component
  coverage. Standalone approval links do not expose the question form; mobile
  and Managed question journeys remain unverified.

- **`resume`, Claude and Pi provider selection after a runner restart:**
  `tests/e2e/test_native_resume_provider_e2e.py::test_connected_native_resume_routes_to_configured_provider`
  (own environment, real server, runner, native CLI and tmux with local model
  endpoints) changes the configured default and restarts the runner. Web/API
  and terminal turns must reach the expected endpoint with the same session
  identity and history. Unchanged defaults, Claude agent provider pins, and
  Pi per-harness provider bindings are control cases. Claude requires an
  environment without machine-wide managed settings; its test config and
  onboarding state are isolated.
- **`resume`, Codex persisted effort after a runner restart:**
  `tests/e2e/test_codex_native_supported_efforts_e2e.py::test_codex_resume_clamps_persisted_effort`
  (own environment, real Codex with mock model replies).
  `tests/harnesses/codex_native/app_server/test_reasoning_effort.py::test_resume_effort_update_times_out_and_closes_client`
  checks that a stalled settings connection, write, or close cannot block resume;
  `tests/harnesses/codex_native/app_server/test_reasoning_effort.py::test_resume_records_an_effort_its_config_write_lost`
  keeps a resumed effort whose config write failed for later updates.
- **`resume`, Codex provider selection after a runner restart:**
  `tests/e2e/test_codex_native_resume_provider_e2e.py::test_connected_codex_resume_routes_to_configured_provider`
  (own environment, real server, runner, Codex and tmux with local model endpoints)
  changes the configured default, restarts the runner, and checks routing from
  chat and the terminal. Unchanged defaults and agent-specific provider choices
  retain their endpoint; history, model, effort and permissions survive.
  `tests/harnesses/codex_native/session/test_terminal_prepare.py::test_prepare_codex_terminal_resumes_with_launch_provider`
  covers the CLI resume call site with configured and unpinned launches.
  A machine-managed provider (`/etc/codex/managed_config.toml`) outranks the
  launch's provider, and Codex 0.166+ refuses the resume with
  `modelProviderMismatch`; the same test and
  `tests/runner/test_app_sessions_native_wake_forwarders.py::test_auto_create_codex_terminal_retries_refused_resume_on_same_thread`
  check the rollout restamp and retry under Codex's provider. Codex 0.166+
  refuses a provider an organization policy disallows with
  `modelProviderPolicyConflict`, recovered the same way under the required provider;
  `tests/harnesses/codex_native/test_codex_native.py::test_preload_codex_thread_retries_provider_refusal_once`
  covers both refusals. Fresh launches
  read Codex's effective provider at app-server start and hand it to the TUI,
  whose thread Codex would otherwise refuse to run;
  `tests/harnesses/codex_native/app_server/test_startup.py::test_start_pins_the_terminal_to_codex_effective_model_provider`
  covers that. A real managed host check needs a private mount namespace for
  `/etc/codex`.
- **`resume`, Codex `/new` followed by Stop session and a new message:**
  `tests/e2e/test_codex_rotated_bridge_relaunch_e2e.py::test_rotated_codex_session_relaunches_into_its_bridge_directory`
  (own environment, real server, host, runner, Codex and tmux; local model replies)
  starts a conversation, runs `/new` in the native terminal, and verifies the
  rotated conversation before stopping its runner. A chat message relaunches
  the session, then a terminal message verifies the reattached TUI. It covers
  retained bridge state and an absent bridge directory. Machine-wide Codex
  managed settings require an isolated container for the local model endpoint.
- **`chat-render`, `steer`, per harness:** use the matrix.
- **`chat-render`, Claude shell commands from the web composer:**
  `tests/browser_ui/chat/test_native_shell_settlement.py::test_shell_mirror_settles_its_bubble_before_the_next_prompt`
  drives the built SPA at desktop and phone widths with controlled backend
  events. The shell prompt remains one user bubble after settlement, with its
  output below it; a following prompt and reload preserve both user turns.
  `tests/e2e_ui/messages/test_native_claude_shell_input.py::test_web_shell_command_settles_before_the_next_prompt`
  covers the real CLI and transcript forwarder through the repro environment.
  It requires Claude Code and tmux; machine-managed Claude settings need an
  isolated container for the scripted model endpoint.
  Before typing, Omnigent dismisses shell mode and the prompt-history search
  with Escape. A typed shell command keeps the box in shell mode through
  Escape, so it is cleared with Ctrl+U instead and never runs;
  `tests/harnesses/claude_native/test_claude_native_shell_mode_draft.py` covers
  it with a fake input box (plain `uv run pytest`). If either surface still
  occupies Claude Code's input box afterwards, the web message is refused with a
  notice to open the terminal, dismiss it, and resend. No message text is typed
  into the pane.
  `tests/harnesses/claude_native/test_claude_native_bridge.py::test_inject_user_message_refuses_a_shell_mode_draft_it_cannot_clear`
  covers the refusal with a fake tmux (plain `uv run pytest`);
  `tests/e2e_ui/messages/test_claude_native_refused_delivery_persistence.py::test_claude_refused_message_survives_reload`
  (own environment; a scripted stand-in for the Claude TUI and real tmux) checks
  that the refused input is still shown after a reload.
- **`chat-render`, Claude shell commands from the agent terminal:**
  `tests/browser_ui/chat/test_native_shell_settlement.py::test_terminal_shell_commands_keep_their_user_turns`
  replays terminal-origin records in the built SPA at desktop and phone widths.
  After a greeting, run `!echo "hi"`, `!ls`, and `!echo "hi"` again. Each shell
  prompt must remain a separate user turn outside the assistant's folded work,
  including after reload. This browser contract does not launch the Claude CLI.
- **`chat-render`, `steer`, Codex shell commands from the web composer:**
  A standalone `!command` runs in the session's shell. Its pending bubble settles
  and its output appears below it; attachments, multiple content blocks and `!!`
  text remain model input. On shared servers, direct Codex shell messages require
  owner access (`LEVEL_OWNER`), including API and automated messages. Codex runs
  these commands as the host process user, outside its thread sandbox and
  model-tool approval path. Collaborators with edit access can still send model
  prompts. Each shell delivery carries trusted owner authorization from the
  server, bound to the exact command at runner ingress. An older server cannot
  authorize direct shell execution: the runner reports an undelivered upgrade
  error and preserves the native session.
  `tests/e2e_ui/messages/test_native_codex_shell_input.py::test_web_shell_input_runs_in_codex_shell_not_as_prompt`
  covers both a first message and an existing session, including rendered output.
  Run it through the repro environment with `--ui-skip-build --video=on` after
  building the SPA. It requires real Codex and tmux with the mock model provider.
  `tests/e2e/test_codex_native_shell_followup_e2e.py::test_web_prompt_during_standalone_shell_gets_model_reply`
  (own environment; real server, runner, Codex and tmux, local mock model) checks
  that a prompt sent during the command receives an answer after it finishes,
  and that an unresolved submission with no running command allows the next
  question through without resubmitting the shell command.
  `tests/e2e/test_codex_native_shell_followup_e2e.py::test_editor_bang_input_cannot_execute_through_an_older_server`
  covers editor rejection and ordinary-prompt recovery with current peers or an
  older server selected by `OMNIGENT_COMPAT_SERVER_PYTHON`.
  Manually, send `!echo hi`, expand its output and check for `hi`. Then send
  `!sleep 5` followed immediately by a question; the question must receive an
  answer. Upload a text file containing `!echo file-content` with an empty
  composer and verify that it reaches the model without running a shell command.
- **`codex-plugin-skills`:** use the
  [Composer recipe](./composer.md#driving-it-with-the-repro-environment) for the
  real CLI catalog regression and recorded browser journey across both
  composers. No model call is needed for discovery; this is separate from
  Settings plugin inventory and vendor-terminal completion.
- **`skill-contents`:** run `tests/host/test_skill_content.py`,
  `tests/server/routes/test_skill_content.py`, and the real-host test
  `tests/e2e/test_host_skill_content_e2e.py::test_host_skill_content` with plain
  pytest. Web coverage is in `web/src/pages/settings/SettingsHarnessesSection.test.tsx`.
  Open installed plugin skills while the plugin is disabled and when the skill
  is not user-invocable. With matching names in two marketplaces or a plain skill,
  verify each plugin page shows its own instructions.
  For both card and gear entry points, open a plain skill and a plugin skill;
  verify markdown, Back, and the truncation note for a body over 256 KiB.
  Remote markdown images must not load. A 501 shows an update hint; inject a
  404 from the contents route and verify the list remains with nonclickable
  skill rows. A 502/504 shows a generic failure. Bodies must be absent from
  the skills listing and host/server logs, with no other files or paths returned.

- **`mcp-tools`:** run `tests/host/test_mcp_tools.py`,
  `tests/server/routes/test_mcp_tools.py`, and the real-host test
  `tests/e2e/test_host_mcp_tools_e2e.py::test_host_mcp_tools` with plain pytest.
  Web coverage is in `web/src/pages/settings/SettingsHarnessesSection.test.tsx`.
  For enablement, also run `tests/host/test_mcp_inventory.py` and
  `tests/server/routes/test_mcp_servers.py`. The non-browser journey
  `tests/e2e/test_mcp_disabled_servers.py` checks both native CLIs, a disabled
  fixture, an enabled control, and the Omnigent relay without building the SPA;
  its `strict` cases do the same with `mcp: {inherit: false}` against a server
  without the MCP flags.
  Strict planning and config parsing are in `tests/test_mcp_disabled_servers*.py`
  and `tests/test_mcp_inheritance.py`.
  Disabled plugin MCP rows stay visible without expansion or probes. Check
  same-name plugins from different marketplaces return their respective tools.
  HTTP probes honor the host's proxy and certificate environment settings.
  From both card and gear entry points, expand a standalone and a plugin server;
  verify the left chevron, immediate expansion, names, count and status dot.
  Collapsed rows must not send probes or start processes. Reopen within five
  minutes to reuse results. Test an HTTP 401, a hanging stdio process and a
  missing executable; expect auth, timeout and unreachable states.
  If both probe slots are occupied, an expired queued request reports that the
  host is busy; collapse and reopen after capacity frees to retry immediately.
  A 501 shows an update hint; inject a 404 from the tools route to retain plain
  rows without expansion. Confirm no raw config, schemas or synthetic secrets
  appear in responses/logs and no probe processes survive cancellation/timeout.
- **`pi-host-mcp`:** run `tests/inner/test_pi_mcp.py` and, with Pi 0.99 or newer
  on `PATH` or in `OMNIGENT_PI_PATH`, `tests/e2e/test_pi_native_host_mcp_e2e.py`
  (it skips on older Pi). Manually, add a server to `~/.claude.json` only, start
  `omnigent pi` with an Omnigent provider, and run `/mcp`: the server is listed
  and connected. A same-name entry in `~/.pi/agent/mcp.json` replaces it, and
  `{"name": {"enabled": false}}` there turns it off. `~/.pi/agent` stays unchanged.
  A server whose env or headers use `${VAR}` connects only when the runner gets
  that variable, for example through `OMNIGENT_RUNNER_ENV_PASSTHROUGH=VAR`.
- **`pi-claude-plugins`:** run `tests/inner/test_pi_claude_plugins.py` and
  `tests/e2e/omnigent/test_pi_claude_plugins_e2e.py` (real Pi, mock model). Manually,
  set `OMNIGENT_FEATURES=pi_claude_plugins` in the environment of the host or runner that
  launches Pi (a server-only setting does not reach it), enable a marketplace
  plugin with a skill and a command in Claude Code, then start `omnigent pi` with an
  Omnigent provider. Run `/<plugin>:<command> focus`: the body expands with the
  arguments. The skill is listed for the model and `/skill:<name>` works. Disable the
  plugin in Claude Code and launch again: both are gone. `~/.pi/agent` stays unchanged.
  Repeat with `~/.claude/plugins/cache` linked to a shared cache: enabled resources
  still load, while symlinked files and resource directories inside a plugin stay skipped.
  Without the flag, nothing changes.
- **`cleanup`:** no single cross-harness test. For each harness in scope, start
  a session, stop it (and separately cancel one during startup), then confirm
  no helper process from that session is still running.
- **`idle-reap`:** start the instance with `OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S=60`
  in the environment of `verify-env start`; the runner log then shows
  `native pane reaper started (idle_timeout=60.0s`. A host-launched runner also
  needs `OMNIGENT_RUNNER_ENV_PASSTHROUGH=OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S`.
  Finish one turn in each harness in scope and stop typing in its pane. A pane
  counts as busy for 120 s after its screen last changed and the reaper scans
  every 60 s, so expect the reap 3 to 5 minutes later. Record the Terminal view,
  then check the runner log for `reaping idle native pane for conversation <id>`,
  that `tool_relay.json` is gone from the session's bridge directory, and that no
  `codex app-server` or `opencode serve` for the session remains. Send one more
  message and check the pane returns with the earlier turn. Component tests,
  plain `uv run --no-sync pytest --reruns 0`: `tests/terminals/test_pane_reaper.py`
  (busy evidence, re-create during a reap, registry coverage) and
  `tests/runner/test_comment_relay.py::test_idle_pane_reap_closes_comment_relay`.
  `tests/server/integration/test_codex_model_change_after_idle_reap.py` covers
  Codex reap-then-resume through a real server with a scripted app-server, not
  the Codex CLI; it crashes an xdist worker, so run it with `-p no:xdist`.
- **`working-status`, opencode-native interrupt (plain `uv run pytest`, no
  vendor model):**
  `tests/runner/test_native_subagent_turn_outcome_delivery.py::test_interrupt_then_quiescence_idle_delivers_cancelled_with_output`
  interrupts through the runner's real event route, and the next idle settles
  a sub-agent dispatch as cancelled with its output.
  `tests/runner/test_native_interrupt_runner.py::test_opencode_interrupt_fallbacks`
  covers missing native session state and a failed interrupt. Neither runs
  OpenCode. With OpenCode 2.0.x on `PATH`,
  `tests/e2e/test_host_opencode_native_mock_e2e.py::test_interrupt_settles_a_held_reply_and_the_next_turn_works`
  interrupts a running turn while the scripted model holds its reply, checks
  the session stays idle and the released reply never appears, then completes
  a follow-up. The harness bench does not register opencode-native, so its
  interrupt probe does not apply.
- **opencode-native usage (component checks):**
  `tests/test_opencode_native_forwarder.py::test_usage_dedupes_identical_posts`
  checks that a rejected report can be retried at turn completion while
  accepted totals remain deduplicated. It controls HTTP responses locally.
- **opencode-native journeys (own environment, scripted model):** needs
  `@opencode/cli` 2.0.18–2.0.x and tmux on `PATH`, in e2e mock mode:
  `uv run --no-sync pytest tests/e2e/test_host_opencode_native_mock_e2e.py --reruns 0 -v`.
  An isolated host binds `opencode-native` to a chat-wire provider on the mock
  model server, so each test scripts its replies and checks the request the
  mock received: reply and routing (`launch-web`), shell approval allow with the
  tool output in the next request and deny (`approvals`), interrupt, model
  switch (`model-and-effort`), fork, and `/compact`. For `cleanup`,
  `tests/e2e/test_opencode_native_startup_cancel_leak_e2e.py::test_opencode_native_startup_cancel_reaps_serve`
  (Linux only) cancels a session during startup and checks its `opencode serve`
  is reaped. CI runs these, the wire-contract test and the OpenCode import e2e in
  the `E2E Harness (opencode)` job, which installs the pinned CLI and sets
  `OMNIGENT_E2E_OPENCODE_REQUIRED=1` so a missing or unsupported CLI fails rather
  than skips; the sharded E2E lane skips them. The wire-contract test,
  `tests/e2e/test_opencode_native_wire_contract_e2e.py::test_opencode_native_wire_contract_against_real_server`,
  checks the API contract without credentials. Live-model checks remain opt-in
  (`OMNIGENT_E2E_OPENCODE_NATIVE=1`): `tests/e2e/test_host_opencode_native_e2e.py`
  on OpenCode's free model for multi-delta streaming and import from the user's
  store. The browser question form
  (`interactive-input`) is
  `tests/e2e_ui/approvals/test_opencode_question.py::test_opencode_question_round_trips_through_web`,
  which feeds the forwarder a form event without running OpenCode. Not covered
  by any of these: catch-up after the server's event stream drops (component
  tests replay captured events), images, and steering into a running turn.
- **`disconnect`, Claude startup (plain `uv run pytest`, no vendor CLI):**
  `tests/harnesses/claude_native/test_claude_native_readiness_exit.py` delivers
  a web message through the public bridge into a real retained dead tmux pane.
  It checks prompt budgets equal to the hard cap and early exit detection with
  longer budgets. `test_claude_native_slow_ready.py` checks successful delivery
  after slow startup, an early crash, the live-pane timeout, and content-free
  failing-operation evidence when tmux exits after readiness. These tests
  exercise the injection used by existing-session and first-message composers;
  CLI typing bypasses the web injection gate. They do not run a vendor model.
  `tests/harnesses/claude_native/test_claude_native_overdrawn_prompt.py` checks
  redraw recovery in single and split tmux windows, the requested pane's exit
  while its neighbor stays alive, a missing target, and a suspended background
  job staying paused during redraw. It uses a scripted TUI
  and real tmux; it does not establish browser or vendor-model compatibility.
- **`disconnect`, Codex transport (plain `uv run pytest`, no vendor CLI):**
  `tests/e2e/test_codex_native_event_stream_disconnect_e2e.py` covers waiting
  consumers, buffered events, explicit close, and startup discovery without a
  deadline. `tests/e2e/test_codex_native_app_server_disconnect_e2e.py` covers
  pending requests, cancellation, and a reply arriving before disconnect.
  Both use real loopback WebSockets with a controlled peer.
  `tests/harnesses/codex_native/test_codex_native_app_server_event_stream.py` adds multiple waiting
  consumers and reconnecting the same client to receive fresh events.
- **`disconnect`, Codex app-server startup (component tests):**
  `tests/harnesses/codex_native/app_server/test_startup.py::test_start_recovers_a_preinitialization_failure_on_the_same_transport`
  runs a controlled child through silence, an unanswered initialize request,
  and a fatal thread-start resource refusal. Its replacement must initialize
  on the same URL and the original child must be reaped. The same module checks
  the one-replacement limit, cancellation during backoff, and permanent errors.
  This launcher is shared by `omnigent codex`, New Chat, and a cold resume on
  an existing session. Run with plain `uv run pytest`; no vendor CLI or live
  provider is used, and the test does not exhaust the host's real resources.
- **`disconnect`, Codex startup consumers (component tests):**
  `tests/harnesses/codex_native/session/test_subscription.py::test_wait_for_thread_started_fails_when_stream_ends`
  checks the CLI error with a fake client;
  `tests/runner/test_codex_startup_telemetry.py::test_startup_failure_is_visible_at_error_and_belongs_to_child`
  checks host-started failure reporting with stubbed discovery. Run these with
  plain `uv run pytest`. The ongoing chat forwarder also consumes native events;
  these startup tests do not prove it stops or recovers after a live disconnect.
- **`disconnect`, browser stream (own environment):**
  `tests/e2e_ui/chat/test_stream_disconnect_stage_matrix.py::test_numbered_output_recovers_across_stream_stages`
  checks output recovery across a real server restart and injected stream-open
  failures. It supplies native-style events; it does not run a vendor CLI.
  Run with plain `uv run pytest` and the browser prerequisites in the skill.
- **`disconnect`, completed Claude Task child (own environment):**
  `tests/e2e_ui/sessions/test_claude_native_idle_handoff.py::test_completed_claude_child_survives_stale_status_handoff`
  uses the real Claude CLI, native child forwarder, two server replicas, and a
  runner tunnel cut. A completed child with stale saved `running` state must
  not acquire a failure on the new replica, in its chat or the Agents panel,
  including after reload. Run with plain `uv run pytest` and the browser
  prerequisites in the skill. Requires Claude Code and tmux; machine-managed
  Claude credentials need an isolated container for the scripted model endpoint.
- **`disconnect`, an already failed session (own environment):**
  `tests/e2e/test_runner_exit_preserves_failure_e2e.py` posts an actual native
  failed-status event, then reports a never-connected runner's exit through
  a real host WebSocket. It checks both a warm cache and a restarted server:
  the original failure remains in the session response and durable labels,
  with no additional turn-failure edge. Run with plain `uv run pytest`; no
  vendor CLI, browser, or model is needed.

- **`subagent-discovery`, Claude (component checks, no vendor CLI):** run
  `uv run --no-sync pytest tests/harnesses/claude_native/forwarder/test_subagent_discovery.py --reruns 0`.
  `test_spawn_record_landing_after_idle_polls_registers_the_subagent[root|helper]`
  checks repeated idle polls with unresolved metadata, no parsing of unchanged
  transcripts, then registration under the right parent when the spawn arrives.
  The same module covers cache invalidation on append and same-size rewrites,
  eviction, deleted files, transient read failures, and existing Task/fork and
  restart behavior. The `slash_command` variant of
  `test_subagent_watcher_preserves_nested_parent_graph_across_restart`
  checks a forked skill without a tool-call ID and its nested helpers.
  These use real transcript files and forwarder code with a mocked HTTP peer;
  they do not measure runner CPU or prove browser rendering.
- **`subagent-discovery`, Claude (manual runner performance):** use an isolated
  server/runner from this checkout, with real Claude Code and tmux and a scripted
  model endpoint. Follow the native prerequisites above; do not use a developer
  daemon or modify machine-managed provider settings. For both web and local CLI
  launch, create three delegated helpers and wait for parent and children to
  finish. In that isolated session's transcript directory, append valid inert
  JSONL records until the root is about 16 MB and each helper about 20 MB. Add
  one extra `agent-<id>.meta.json`, copying a helper's shape but giving it a
  unique `toolUseId` absent from all transcripts. Sample the session's runner
  CPU and read rate for 60 seconds, then repeat with helper JSONL files moved
  outside the watched directory and restored. Compare with the same runner's
  idle baseline: unchanged large files should not cause sustained extra parsing
  or CPU. Delegate again and check that the new child appears once under the
  right parent in Agents. Record revision, OS, Claude version, mock routing,
  sandbox and launch path with the measurements and UI evidence; a Linux run
  does not establish the reporter's macOS result. This is a manual recipe,
  not maintained real-runner automation.

- **`plugin-inventory` (component and host tests):**
  `tests/e2e/test_host_plugins_e2e.py::test_host_plugin_inventory` starts a real
  host against the test server and checks metadata and secret exclusion.
  `tests/host/test_plugins.py`, `tests/server/routes/test_plugins.py`, and
  `tests/server/integration/test_host_tunnel_route.py::test_host_tunnel_routes_plugins_result_to_future`.
  Run `pnpm --dir web test src/hooks/useHarnessInventory.test.tsx src/pages/settings/SettingsHarnessesSection.test.tsx`.
  Open Settings → Harnesses, select the test
  host and Claude Code, then Plugins. Verify name, version, marketplace, enabled
  state, and hook/command labels from the host. Open a plugin, inspect its
  description and Skills/MCPs tabs, then return with Plugins. Repeat via the
  harness card's Settings gear and switch to Plugins. Installed disabled plugins
  remain visible. For an older host (501) or server (404), verify that the
  derived skill/MCP plugin listing still works; a 502 shows an inventory error.
  Codex and Cursor keep their existing derived listings.

**Pi persisted history:** for `chat-render` and `tool-history`, complete a
prompt and tool turn, then reload Chat: each persisted item appears once.
Stall a history POST and confirm policy ALLOW/DENY still runs. A result must
wait for its call to be accepted. Retries retain item IDs; repeated tool/message
callbacks coalesce, while a repeated input callback is a separate prompt.
A terminal prompt appears in Chat as soon as Pi accepts it, before turn
routing or a pending settings change completes, and a queued steer stays
visible while the current tool runs. A prompt Pi consumes without an `input`
callback still appears once; an expanded skill or prompt template does not
appear a second time, and prompts Pi discarded before consuming them do not
hide later ones.
For a Pi child, stall final-answer delivery: idle may update, but the parent
must receive no completion until the answer is saved. Exhaust delivery and
expect a failed result instead of an old answer. A later prompt must not extend
the previous history wait; an obsolete outcome must not retry into a newer loop.
If a follow-up is queued before delivery finishes, the parent must wait for
that continued work and receive its final answer.
Interrupt a running tool and expect cancellation. Compaction must leave the
runner idle without completing the parent's task. Queue bounds, retry budgets and shutdown
limits live in `createHistoryQueue`; delivery is memory-only. Older servers
may omit the status-only observation and lack `source_id` deduplication.
`tests/harnesses/pi_native/test_pi_native_extension.py` covers extension behavior;
`tests/server/routes/test_subagent_status.py` covers status-only forwarding;
`tests/server/routes/test_native_failure_output.py` covers result selection;
`tests/runner/test_native_subagent_turn_outcome_delivery.py` covers runner idle
and confirmed outcomes;
`tests/server/integration/test_sessions_external_item_idempotency.py` covers
persistence deduplication. These checks do not establish desktop rendering parity.

**Pi rebuilt history:** converter pairing/name cases in
`tests/harnesses/pi_native/test_pi_native_resume.py` cover matching, reordered
and duplicate results, results stored after a message sent during their call,
missing calls, and calls, including interrupted or malformed ones, that reuse an earlier call's id. Unmatched outputs retain their content as labeled, untrusted
tool data without inventing a call; matched results retain their names and pairing. The existing
`tests/e2e/test_pi_native_resume_duplicate_tool_result_e2e.py::test_cold_resume_does_not_replay_duplicate_tool_result`
checks real server/runner serialization with a stub Pi process.
`tests/e2e/test_pi_native_fork_parallel_tool_results_e2e.py::test_pi_native_fork_rebuild_keeps_parallel_tool_results_adjacent`
uses real Pi with scripted providers: an Anthropic tool turn forks onto Anthropic
or OpenAI Responses with an unmatched stored output. The Responses case also
stops Pi, removes its isolated local history file and cold-resumes. Both retain
parallel results and recovery text, and the follow-up succeeds.
`tests/e2e/test_pi_native_fork_parallel_tool_results_e2e.py::test_pi_native_cold_resume_keeps_result_before_message_sent_during_tool`
steers a message into a running real Pi `bash` call, then cold-resumes; the provider
receives the real result before that message instead of a synthetic missing result.

For a manual check, fork an affected session onto a Responses model and send a
follow-up; expect retained output without an orphan-call HTTP 400. Reload Chat
and confirm the reply appears once; ask another question and confirm the copied
tool values reach the model without executing the tools again. Repeat after
stopping the isolated test terminal and removing its local session file. Existing
local files are reused unchanged. For Gemini, fork tool-containing history and
send a follow-up; expect no empty `function_response.name` error. These automated
checks do not prove live providers, browser rendering or thought-signature parity.

For the shared native tool relay's approval deadline, run
`tests/harnesses/claude_native/test_claude_native_bridge.py::test_relay_approval_outlives_execution_and_http_timeouts`
and `::test_relay_mcp_cancellation_releases_pending_approval`. These use the real
HTTP relay and stdio helper with a harmless callback and short test deadlines;
they do not launch a vendor CLI. The same module checks concurrent calls,
approval expiry, and uncertain completion after a write. Execution-budget
accounting is covered by `tests/runtime/test_tool_call_deadline.py`.

For a human check in an isolated instance, use a native session in Chat, in a mode
that asks for approval (in a session you started, automatic modes, modes that skip
approval and Pi outside Omnigent's `ask` mode create it unreviewed), to ask
for an automation named "Approval deadline check" with harmless instructions
and a first run well after the test. Leave its create approval pending for
more than five minutes:
the agent must not report a tool failure or claim creation, and the automation
must not exist yet. Approve and confirm exactly one automation appears.
Repeat with Reject and with cancelling the turn: no automation should appear,
and cancelled approvals must no longer be actionable. Repeat the request from
the native terminal and answer the same approval in Chat or Inbox. Remove the
throwaway automation afterward. The 30-second save-request timeout is unchanged.

The native client's own deadline must exceed the wait being tested. Codex 0.166.0
has a separate 300-second MCP deadline that does not extend with relay progress.
For a bounded before/after demo, set the isolated instance's
`harness.codex-native.app_server` command to `codex` and its args to
`["-c", "mcp_servers.omnigent.tool_timeout_sec=600"]`, then leave approval pending
for 345 seconds. A TUI-only launch argument does not configure the separate
app-server's MCP client. This isolates the relay's unchanged 300-second execution
budget; it does not prove the default client can wait for a full approval day.
With the default client deadline, cancellation must clear the approval without
creating the automation. Record the client configuration with the evidence.

Native sessions also get `sys_reminder_set`, which parks on the same approval
gate with a shorter prompt: the reminder's time, resolved as the tool will
(`at <UTC minute> UTC`, or `N seconds after approval, rounded up to the next
minute`), and its full message, which arrives later as a new turn in the same
session. Native Claude Code and Codex skip that prompt for a valid reminder and
still refuse a malformed one; Claude's plan mode, an explicit ask rule or hook for
the tool (Claude), or a `prompt` approval mode in launch args, the user's config or
managed config (Codex) still asks.
`tests/policies/builtins/test_safety.py::test_ask_on_scheduled_task_change_asks_for_a_reminder`
covers the prompt, `::test_reminder_approval_shows_the_resolved_time_whatever_the_raw_text`
covers padded and long-fraction times, and `::test_reminder_approval_denies_a_time_the_tool_would_reject`
and `::test_ask_on_scheduled_task_change_denies_a_reminder_without_message` cover
the denies. `tests/e2e/test_claude_native_unprompted_tools_e2e.py` and
`tests/e2e/test_codex_native_unprompted_tools_e2e.py` cover the native Claude Code
and Codex calls that skip the prompt. For a human check in an isolated instance
started with `OMNIGENT_FEATURES=one_time_automations` (one-time automations are
off by default; the database scheduler, `automations_v2`, is on by default; without
either the tool refuses), ask a native session of a harness that keeps the prompt,
in a mode that asks for approval, to remind it in 15 minutes. Reject the approval and
confirm `sys_scheduled_task_list` shows no `Reminder: ...` task. Ask again,
approve, and confirm the list shows one while the Automations page does not, that
the message arrives as a new turn about 15 minutes later, and that
`GET /v1/scheduled-tasks/{id}` then reports it `completed`.

A session's own `sys_watch_set` and `sys_reminder_set` skip the prompt in those
modes, and in a Claude SDK session whose live worker runs `auto` or
`bypassPermissions` (only the session's bound runner can report that). A session
started by another agent, as a child or as a top-level worker that only its
created-by label ties to its creator, skips it only when one owner runs every
session up to the one a person started, each in that root's mode or a stricter
one. A Claude SDK, Pi or ACP session anywhere in that chain keeps the prompt, and
so does a link the server cannot trace. A wakeup the ordinary rules already allow,
such as the native reminder exceptions above, stays allowed without that check.
With the `worker_task_chain_review` release flag on, in a chain that qualifies, the
worker's task creates and updates get the strictest review that any session in it
would get if a person had started it, so they still ask if any session in the chain
would ask. With it off, they ask.
Once a session runs 5 watches, the next one asks; watch calls sent together also
count the ones still under review ahead of them. When the call reports no count
(Pi sends its tools straight to the server), a Claude SDK session asks and a
native session keeps only the runner's own limit of 16.
`tests/e2e/test_claude_sdk_unattended_wakeups_e2e.py` covers the Claude SDK case
and `tests/e2e/test_nested_agent_permission_mode_e2e.py` the agent-started one,
including a worker's scheduled task.

**`space-tools`:** start the instance with `OMNIGENT_FEATURES=spaces` and ask a
native session to build a small space; it should call `sys_space_create`,
`sys_space_revision_create` and `sys_space_publish`, and the space appears as a
tab beside the session. `tests/runner/test_space_tool_dispatch.py` covers the tools
against the real app, including retries and independent calls that share a call ID.

## Gotchas

- An enterprise `managed-mcp.json` applies to every Claude Code process on the
  machine, whatever its `HOME` or `CLAUDE_CONFIG_DIR`, including other test
  runs and the developer's own sessions. Drive `claude-managed-mcp-relay` only on
  a disposable machine, and never overwrite a file an administrator deployed.
  Outside Omnigent the relay entry's variables are unset, so a hand-started
  `claude mcp list` reports `omnigent` as failed; that is expected.

- Relay approval waits retain one pending request slot. Vendor clients that do not
  honor MCP progress notifications can still impose their own shorter deadline;
  the relay cancels its pending approval when the client disconnects. A timeout
  after execution starts has an unknown outcome and cannot undo a committed write.

- Long-term memory is separate from a harness's own memory. With managed memory
  on, Omnigent disables Codex memory and turns off Claude Code auto memory
  unless the runner already sets `CLAUDE_CODE_DISABLE_AUTO_MEMORY`. After opting
  out, new sessions preserve the harness's own defaults and settings, including
  `CLAUDE_CODE_DISABLE_AUTO_MEMORY` and `features.memories`. Claude Code started
  outside Omnigent still uses its own
  memory. Its
  host-local notes can then answer a recall question by themselves and make
  `long-term-memory` look like it works when it doesn't, so recall from a
  different harness for a cross-harness check. The built-in `memory_get`,
  `memory_list`, and `memory_search` MCP tools are marked read-only;
  `memory_write` and `memory_delete` are not. In every Claude mode but plan, the
  managed Omnigent relay allows enabled built-in `memory_get`, `memory_list` and
  `memory_write` automatically, and `memory_search` too in `dontAsk`; it never
  automatically allows deletes, and plan mode keeps its prompt. This applies to
  the dynamic relay and to the enterprise relay when configured, not to colliding
  proxy tools, and needs a Claude Code whose hook input names the MCP server
  (not 2.1.161). Codex runs the read-only tools without a card and asks before
  `memory_write`, unless its permission settings say otherwise.

- For user/project defaults and startup-argument precedence, use
  [Preferences and config defaults](./preferences.md). The read-only Startup
  configuration and plugin inventory do not expose shared-preference controls.
- A change to shared native-harness behavior (cleanup, idle handling,
  approvals, sign-in state, resume) must be checked on every harness it claims
  to cover. List the harnesses you actually drove; "all harnesses" means all
  twelve rows above.
- Approval and permission callbacks come from several harnesses, not only
  Claude. Restricting a gate to one harness breaks the others' approvals.
- Claude directory grants cover only the displayed directories for the session.
  A symlink may require both its visible and resolved paths. A mode switch alone
  does not grant directory access, and read-only rules are separate grants.
- Idle reap: an open Terminal view spares a pane only for 120 s after human
  input, so leaving it open does not keep the pane. With the default one-hour
  window an idle top-level runner can exit first and clean everything up,
  which hides a leak; use the short window. The reaper logs reaps, not spared
  panes: for one that never goes, check for a screen that keeps changing, a
  fresh approval marker, and a `running` record the server still agrees with.
- Needing sign-in and not being installed are different states with different
  prompts. Reproduce on a host with the same credential situation as the reporter.
- Some harnesses have a sign-in flow of their own when launched outside
  Omnigent's managed setup; the managed and unmanaged paths behave differently.
- The mock instance proves Omnigent's integration with Claude and Codex, not a
  live vendor model. A passing mock run is not evidence for another harness.
- Codex's background title requests can echo the user's prompt on another model.
  Identify the user thread when checking its outgoing model and effort, and
  script repeatable replies so title generation cannot exhaust the turn's reply.
- A transport check is not a full reconnect journey. To verify that claim,
  use an isolated configured harness, interrupt only its test connection, then
  resume and send another turn; check both terminal and chat for missing or
  duplicate output. Record an unavailable live check explicitly. Codex checks
  above do not cover other harnesses' transports or runner-tunnel recovery.
- The harness registry declares which harness supports effort, approvals, and
  resume. Check it before assuming a column applies.
- OpenCode answers an interrupt even when nothing is running, and Stop returns
  success either way, so an accepted interrupt does not prove a turn was
  stopped. Check the session state and the model request instead.
- OpenCode's scripted journeys bind the harness to the mock in their own
  host's config. Do not add that binding to the shared verification instance:
  any inference binding changes how the runner builds every harness's spec,
  so Claude and Codex runs there would no longer match production defaults.
- Script OpenCode replies to require the turn's tools, as the mock suite does.
  A tool-less request to the same model (for example a session title) could
  otherwise consume the turn's reply.
