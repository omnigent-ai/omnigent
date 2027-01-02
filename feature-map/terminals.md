# Terminals

A session can show a live terminal next to or instead of the chat. There are two
kinds that look alike but are separate surfaces: the agent terminal, which runs
the native harness behind the Chat/Terminal switcher, and user shells, which a
user opens from the workspace rail. Both attach to a terminal on the session's
host, survive view switches, reconnect after a dropped connection, and must
reattach when the session moves to another host.

## Sub-features

- `agent-terminal-view`: the Chat/Terminal switcher shows the harness terminal
  and returns to chat with the terminal's content kept. States: starting up
  (no Resume action), automatically restarting on an online host, stopped
  (Resume offered after recovery fails or when the host is offline), connected.
  Automatic recovery runs once when opening Terminal. Leaving it open does not
  revive an idle-reaped pane. Failed recovery stays manual across view switches.
- `user-shell`: open a shell, type into it, and close it.
- `sandboxed-claude-inference`: in a sandboxed Claude SDK session, a terminal
  can use Claude inference automatically while parent credentials stay hidden.
- `scrollback`: scroll back with the mouse wheel (including programs that track
  the mouse), by touch on phones, and by keyboard.
- `touch-keys`: on a touch device, a key bar under a terminal sends the keys a
  phone's keyboard lacks: Esc, Tab, the arrows, and a one-shot Ctrl that turns
  the next typed letter into its chord (Ctrl, then B, sends Ctrl+B).
- `find`: on macOS, ⌘F with focus in a terminal opens a find bar over it (⌘K
  **Find…** opens it on every platform; elsewhere Ctrl+F stays the shell's). It
  searches the scrollback newest match first, with case, whole-word and regular
  expression toggles; Enter and Shift+Enter step, Esc closes and returns focus.
  An older desktop app opens its own find bar instead, which can't see terminal text.
- `reconnect`: after the terminal connection drops, the terminal shows that it
  is reconnecting and then reattaches without user action.
- `host-switch-reattach`: after "Switch host…", both the terminal strip and the
  agent terminal attach to the new host's terminal, not the old one.
- `direct-attach`: when the runner is on the same machine the terminal connects
  directly, and falls back to the relay when the direct route is unreachable.
- `tmux-outage`: terminals stay usable through temporary tmux health-check
  failures and still notice a real exit afterwards.
- `file-path-links`: in the agent terminal and user shells, a printed path to a
  workspace file (`src/app.ts:12:5`, a grep hit, a traceback's `"lib/run.py",
  line 7`) becomes a link on hover once the workspace listing confirms the file.
  Clicking it opens the Files viewer at the cited line. Relative paths are read
  against the workspace root, not the shell's cwd. Missing files and paths
  outside the workspace stay plain text.
- `hidden-terminal`: in chat view, the background terminal never draws over the
  chat or composer.
- `dialog-routing`: when the harness is waiting on a dialog in its terminal, chat
  says so and routes the user to the terminal. When Claude Code still reports a
  running turn but its input box has been hidden for 15 seconds (for example a
  dialog opened while a reply streams), chat says something in the terminal may
  need input, and the sidebar row moves to Needs attention with a "May need input"
  tag, until the input box returns. `!` shell mode, the ctrl+r history search
  and a draft quoting a dialog's title keep the input box in use, so they do
  not count as hidden. A runner connected to an older server sends no alert.
  Sending a Claude chat message or changing its settings returns an open
  detailed transcript view to its input box with Ctrl+O before typing.
- `side-chat-view`: a side chat follows the main session's Chat/Terminal choice.
  In Terminal view its Workspace tab shows the side chat's own agent terminal
  when it has one (e.g. Claude native), and its chat otherwise.
- `split-panes`: behind `splittable_terminal_view_ui`, split the Terminal view
  into shell panes, resize them (each side stays within 25–75%), and close them.
- `file-input`: behind `terminal_file_upload`, a file pasted or dropped on any
  terminal is taken by the page instead of being lost or typed as its bare name.
  In the desktop app on macOS or Linux, items dropped on a terminal whose session
  runs on this computer's host are typed as their own paths, files and folders
  alike, as escaped shell words with no Enter; the drop cue says "Drop to add the
  path". Elsewhere (a session on another host, a session with no host, a pasted
  file, the browser, or an older desktop app) up to 10 files are sent one at a
  time to the terminal's host, staged there owner-only, and their staged paths
  typed the same way; the drop cue says "Drop to add the file", and a progress
  notice offers Cancel. Unsandboxed shells stage under the data dir's
  `omnigent-terminal-files/`, sandboxed ones under their own private directory,
  and a sandbox without one is refused. Staged files go when the shell closes or
  exits. Folders, more than 10 files, files over 10 MB, Windows hosts and
  refused types get a notice instead. Text pastes are unchanged, including a copy that carries text
  beside an image (spreadsheet cells, rich text). With the flag off every gesture
  behaves as before.

## How to get to it (user POV)

**Agent terminal** (sessions whose harness has a terminal):

Native subagents that share a parent's terminal show their work in chat and have
no Chat/Terminal switcher. Open the parent session to use its terminal. Children
with their own terminal retain the switcher.

- Use the Chat/Terminal switcher in the session header. While a split shows beside the
  chat, it sits in the agent pane's row.
- Press ⌘/Ctrl+Alt+\ to toggle between Chat and Terminal view. The chord is
  off while a rail-opened shell owns the main view.
- On a phone, use the view mode choice in the header menu.
- On a touch device, the terminal key bar (Esc, Tab, Ctrl, arrows) sits under
  the agent terminal. It isn't shown with a mouse or to a read-only viewer.
- Choose Resume when the terminal shows as stopped.
- With Terminal selected, open a side chat (**+ → Start a new side chat**); its
  Workspace tab shows its terminal once the side chat starts. Switch to Chat and
  the tab shows its chat.
- On desktop with `grid_sessions_display_ui` on (the default), use each grid cell's header switch.
  The shortcut targets the active cell; shells remain in the shared Workspace.
- On desktop with `splittable_terminal_view_ui` enabled, use the header's "Split
  right" / "Split down" buttons in the classic Terminal view and pick a shell type.
  They and their chords don't show in the panes view below, which splits from its
  panes; they do while the classic view stands in for a panes view that failed to
  render. Drag a divider (or focus it and use the arrow keys along its axis) to
  resize. "Close pane" kills the focused shell at once when it's idle, and asks
  first otherwise; the agent pane cannot be closed. Panes are saved per session in
  this browser and show only
  for desktop owners outside grid cells. ⌘/Ctrl+Alt+Shift+\ splits right and
  ⌘/Ctrl+Alt+- splits down with the default shell, skipping the picker; the
  chords work only while those buttons show. ⌘/Ctrl+Alt+Shift+] / [ focus the
  next / previous pane. All of them work with focus inside a terminal.
- On desktop with `workspace_sidebar_v2` on, a session owner's Terminal view is
  the panes view: the agent's terminal is one pane, ⌘D splits it with a shell,
  ⌘⌥ plus an arrow key moves between panes, ⌘K lists the pane commands, and each
  pane's title strip has a menu with Close pane. While a split shows, Chat keeps
  the panes on screen with the web chat as the agent's pane, and ⌘D from its
  composer splits again. Before any split, ⌘D and ⇧⌘D in Chat split the lone chat
  too, from its composer or after a click on its transcript, unless a fullscreen
  view is open over it. With the flag off, the classic Terminal view above stays.
- A split pane's title (its icon and name) is its drag grip: hovering it shows a pill with a
  move icon. A strip too narrow for its name keeps the icon as the grip; one too narrow for the
  icon too moves from anywhere. Move pane in the strip's menu and in ⌘K moves it from the keyboard.
- With workspace sidebar v2 only the title moves a pane, and a double-click elsewhere on the
  strip maximizes it; without it the whole strip does both. There too, a pane whose shell exits
  closes at once, and the pane beside it takes the keyboard.

**User shells:**

- Open a new shell from the workspace rail on desktop, or from the header menu
  on a phone. The Shells panel and the phone's Shells drawer offer **New shell**
  only to the session owner, and not in a read-only sub-agent session (a Claude
  Code sub-agent, or a closed sub-agent other than a Codex side chat); its shells
  stay read-only there. The workspace rail's **+** menu offers a shell to editors
  as well, but leaves it out below edit access and in a read-only sub-agent
  session, where **Browser** stays.
- On a touch device, the same key bar sits under each shell. The `touch-keys`
  e2e test opens a shell from the phone's header menu (**Shells → New shell**).
- In a sandboxed Claude SDK session, use that shell or an agent-launched
  terminal to run the Claude CLI; model access is available without entering a
  credential in the shell.
- Press Control+` (on every platform) to open a shell of the remembered default
  type, also from a focused terminal. The chord is inert while the host is
  offline, the session is stranded, or a shell is still being created.
- In the desktop app, Control+` or File → New Terminal does the same, also
  while an embedded browser tab has focus. The menu item is disabled whenever
  the chord would be inert.
- In any terminal, hover a printed workspace file path (`grep -Hn` hits, compiler
  diagnostics, tracebacks) and click it to open the Files viewer at the cited line.
- Select an open shell from the rail's shell list; close it from its tab.
  In the Electron desktop app, Cmd/Ctrl+W also closes the selected visible
  workspace tab, using the same terminal confirmation. A read-only viewer's
  terminal stays open. Cmd/Ctrl+Shift+W closes the window.
  Below edit access, and in a read-only sub-agent session even for its owner,
  the workspace rail closes no shell: a shell's tab has no close button,
  Cmd/Ctrl+W leaves it open, and Close other tabs or Close all tabs leave
  shells open.
- Closing a shell, from any of these places, first asks its runner what it runs. A shell
  idle at its prompt closes without asking; a busy one asks and names its job, such as "vim is
  running in zsh". When the runner can't answer within half a second, the server is too old to
  serve the check, or the shell was typed into meanwhile, it asks as before. In the rail, a grid
  cell or the split controls, closing another shell while the first is still being checked
  joins the two: both close, or one question asks about both. The tabs sidebar keeps the first
  shell open instead.
- Right-click any open workspace tab, or open the rail's panel picker (⌄), and
  choose Close other tabs or Close all tabs. Shells in the batch close together
  after one confirmation ("Close N shells?"). The batch's other tabs close
  right away, so cancelling keeps only the shells open.
  Closing the last open tab leaves the rail open on its page, such as Files.
- Tabs sidebar: with `workspace_sidebar_v2` on, in a desktop app or desktop browser (not a
  touch client), shells open as tabs in the workspace sidebar. The
  session-actions menu's **Shells** shows the session's selected or last shell tab,
  or a New tab to start one. On the New tab, **Terminal** opens the default shell;
  its chevron lists the available shells, and typing a shell's name finds it directly.
  Right Arrow on the Terminal card opens that menu; while searching, the shells are rows instead. A shell tab that can't show its terminal yet says why:
  **Resume session** appears when the session isn't running, for anyone who can edit it
  (a viewer is told to ask an editor), and **Try Again** appears when the shell list
  can't be read or doesn't show the shell within 20 seconds. While the session's sandbox
  is asleep or failed to wake, the tab shows the same sandbox notice as the other
  workspace panes, with **Resume sandbox**, or **Retry** after a failed wake, for those
  who may resume it. The strip's All tabs list shows shells under **Shells**; a row's × or
  Cmd/Ctrl+Backspace closes that one shell with the same terminal confirmation as its tab.
  Group closes there leave shells open.
- Sidebar splits: for a session owner, ⌘D in a sidebar shell tab splits it with a new shell.
  The split shows as one strip entry named for its focused shell, such as "zsh +1", and
  focusing a pane selects its shell's tab. Closing the entry, from its ×, its menu's **Close
  split** or Close tab's chord (⌥⌘W), asks once ("Close 2 shells?") and ends every shell in it;
  a pane's own **Close pane** ends just that pane's shell. Move Tab Left and Right move the
  entry whole. Its panes take the panes view's keys and ⌘K commands: ⌘⌥ plus an arrow key
  moves between them, and ⌘K lists Maximize pane (Restore panes while one fills the split),
  Equalize panes, Move pane…, the Swap and Focus commands, and Close pane. A close that
  can't end its shells keeps their tabs and says so once, naming each, such as "Couldn't
  close zsh and bash. They're still running."
- Tabs as panes: in a terminal-first session's panes view, a session owner can show a
  workspace sidebar tab as a pane beside the chat and the agent's terminal. Right-click the tab
  and choose **Move out of sidebar**, or run ⌘K's **Move workspace tab out of sidebar** for the
  selected tab; an ended shell or a split with no room left says why it can't. Or drag the tab out of the
  strip onto the panes: a preview marks the spot under the pointer, the release opens it there,
  and Escape puts it back. A shell opens as the same running shell. While a tab is a pane it
  leaves the strip, All tabs and ⌘K's tab rows; its pane can close it or move it back to the
  sidebar. When the sidebar's last tab becomes a pane, a New tab takes its place. Elsewhere, a
  shell the panes view split keeps its sidebar tab, which says it's open in the Terminal view.

**After the session moves:** open the host badge, choose "Switch host…", pick
another host or a new sandbox, then look at both the terminal strip and the
agent terminal.
Sandbox-backed sessions, including Databricks Sandbox and Arclet, cannot switch
hosts. Their "Switch host…" item is disabled; hover or focus it for the
unsupported explanation.

**Local terminal:** a native harness launched from the CLI runs in the user's
own terminal; see [native harnesses](./native-harnesses.md).

## Driving it with the repro environment

Preconditions: a running instance (`verify-env start`, then `verify-env
doctor`) and the built web UI. The mock instance has Claude and Codex terminals;
other harnesses need their real CLIs. Run each test through the instance:

```sh
verify-env run -- python -m pytest <test> --ui-skip-build --video=on \
  --output="$VERIFY_EVIDENCE/terminals"
```

- **`agent-terminal-view`:**
  `tests/browser_ui/chat/test_terminal_auto_resume.py` covers automatic recovery
  through the desktop switch, keyboard shortcut, mobile menu and grid switch,
  plus failed attempts followed by manual Resume, including a cached closed
  terminal that stays mounted during recovery. It uses the built SPA with
  mocked host, retry and terminal transports; run with
  `--browser-ui-skip-build --reruns 0 --video=on`.
  Grid cells: `tests/browser_ui/chat/test_session_grid.py` covers two real xterm
  surfaces against mocked terminal WebSockets, independent input, per-cell
  switches and keeping connections across view changes. Run without a server
  using `--browser-ui-skip-build --reruns 0 --video=on`.
  `tests/e2e_ui/shells/test_new_shell.py::test_starting_terminal_view_shows_loading_without_resume`,
  `tests/e2e_ui/shells/test_new_shell.py::test_stopped_terminal_view_keeps_resume`.
  The stopped state with a selectable empty terminal (own environment):
  `tests/e2e_ui/shells/test_new_shell.py::test_empty_terminal_view_remains_selectable_and_resumable`
  kills the session's runner, so it fails under `verify-env run`; run it with
  plain `uv run pytest`.
  Native child ownership and live output (opt-in, own environment):
  `tests/e2e/test_codex_native_child_visibility_e2e.py`.
  This uses real Codex credentials and holds a child command open while checking
  the parent terminal and child chat; see the prerequisites in
  `tests/harnesses/codex_native/forwarder/README.md`.
- **`user-shell`:**
  `tests/e2e_ui/shells/test_new_shell.py::test_new_shell_launches_and_opens`,
  `tests/e2e_ui/shells/test_new_shell.py::test_new_shell_accepts_typed_command`.
  A program's terminal queries get exactly one reply:
  `tests/e2e_ui/shells/test_new_shell.py::test_shell_program_gets_one_reply_to_a_cursor_position_query`.
  Closing a shell has no e2e coverage: close its tab, confirm, and expect the
  tab to disappear.
- **`sandboxed-claude-inference`:**
  `tests/inner/test_claude_worker_containment.py` runs the real Claude CLI in a
  sandboxed tmux shell and through `sys_terminal_launch` / `sys_terminal_send`
  against a local TLS model provider. It checks successful inference, hidden
  parent credentials and denied direct network access. Set
  `OMNIGENT_CLAUDE_CLI_E2E=1` and follow
  [the worker prerequisites](../docs/CLAUDE_SANDBOX_TESTING.md); a passing
  mock-provider run does not establish live Anthropic authentication.
- **`split-panes` with `workspace_sidebar_v2`:**
  `tests/e2e_ui/shells/test_panes_view.py` splits, moves between, lists and
  closes panes in the Terminal view, and splits from Chat's composer beside a split.
  It also splits a sidebar shell with ⌘D, keeps both shells connected across a reload,
  and closes the split's strip entry whole; it checks the entry leaves the strip, not
  that the runner deleted both shells.
  `tests/e2e_ui/shells/test_sidebar_tab_as_pane.py` opens a sidebar shell as a pane from its
  tab menu, and drags a shell's tab over a split, where it previews and opens beside it.
- **`file-input`:** `tests/e2e_ui/shells/test_terminal_file_input.py` pastes a
  file with its name as text, pastes cells beside an image, and drops a file on a
  real shell with the flag on and off, and reads what the shell received: with
  the flag on, each file's escaped staged path, a 0600 file that the session's
  files list doesn't show, removed when the shell closes. Unit tests cover the
  drop on the agent terminal not reaching the chat composer. A third journey gives the
  page a desktop bridge that answers a path with spaces, a quote and shell syntax,
  and checks a real shell reads the typed word back as that exact path.
  `web/electron/e2e/desktop_terminal_local_paths.e2e.js` drags a file and a folder
  onto the real desktop shell and checks main answers their own paths. A real
  Finder drag isn't automated: in the desktop app with the flag on, drag a file
  from Finder onto a shell of a session on this Mac and expect its escaped path at
  the prompt. For a session on another host, expect "Adding file" with a
  percentage and Cancel, then the staged path at the prompt; Cancel before it
  finishes types nothing. With the flag off, expect neither.
- **`agent-terminal-view`, `user-shell`, `split-panes`, keyboard:** no e2e
  coverage; component tests `web/src/hooks/useViewModeToggleHotkey.test.tsx`,
  `web/src/hooks/useNewShellHotkey.test.tsx`,
  `web/src/hooks/useTerminalSplitHotkey.test.tsx`,
  `web/src/hooks/usePaneCycleHotkey.test.tsx`,
  `web/src/shell/TerminalSplitControls.test.tsx` and
  `web/src/shell/MainTerminalView.test.tsx` (`pnpm --dir web test`). Manually,
  in a Claude or Codex session with the composer focused: press ⌘/Ctrl+Alt+\
  twice and expect Terminal view, then Chat view; press Control+` and
  expect a new shell tab to open and take focus. With `splittable_terminal_view_ui`,
  in Terminal view with the agent terminal focused, press ⌘/Ctrl+Alt+Shift+\
  and expect a default shell pane on the right that takes typing; press
  ⌘/Ctrl+Alt+Shift+] and expect typing to reach the agent pane again.
- **`scrollback`, wheel:**
  `tests/e2e_ui/shells/test_new_shell.py::test_shell_wheel_scroll_reaches_mouse_tracking_program`
- **`scrollback`, touch:**
  `tests/e2e_ui/mobile/test_terminal_touch_scroll.py::test_terminal_touch_swipe_scrolls_back`
- **`touch-keys`:**
  `tests/e2e_ui/mobile/test_terminal_touch_keys.py::test_phone_sends_control_keys_to_terminal_program`
- **`scrollback`, keyboard:** no e2e coverage. In a Codex terminal with more
  output than fits, press Page Up and expect older output; then check that the
  Codex terminal's other keys still behave as before.
- **`reconnect`:**
  `tests/e2e_ui/shells/test_terminal_bridge_reconnect.py::test_embedded_terminal_reconnects_after_transport_close`
- **`host-switch-reattach`:**
  `tests/e2e_ui/sessions/test_host_switch_reattaches_terminal.py::test_switching_host_reattaches_the_web_terminal`
  covers the terminal strip. The agent terminal has only web unit coverage:
  after the switch, open Terminal view and expect the new host's terminal.
- **`direct-attach`:**
  `tests/e2e_ui/shells/test_terminal_direct_attach.py::test_terminal_upgrades_to_loopback_attach_when_runner_is_local`,
  `tests/e2e_ui/shells/test_terminal_direct_attach.py::test_terminal_falls_back_to_relay_when_loopback_is_unreachable`
- **`tmux-outage`:**
  `tests/e2e_ui/shells/test_antigravity_tmux_recovery.py::test_antigravity_survives_probe_outage_then_detects_exit`
  (opt-in; Antigravity only).
  `tests/harnesses/claude_native/test_claude_native_overdrawn_prompt.py::test_pane_liveness_reads_the_requested_pane`
  checks both shared WebSocket probes against real split tmux panes, including
  an exited neighbor. This is a process check without a browser or vendor CLI.
- **Launch failure and cancellation (plain `uv run pytest`, own tmux):**
  `tests/terminals/test_launch_failure_cleanup.py` checks a missing tmux
  executable at spawn and cancellation after a real pane starts, including
  during the initial liveness check. Each must release its private directory
  and tmux server before registry ownership; a caller cancelled during that
  cleanup still gets a completed close first. This registry is shared by native
  agent terminals, user shells, and `sys_terminal_launch`; no vendor model or
  browser is used in these process checks.
  `tests/e2e/test_terminal_launch_retry_cleanup_e2e.py` also drives the runner's
  resource facade through three failed launches and a successful retry for
  Claude/Codex terminal roles and an auxiliary shell. The successful real pane
  must accept input, and final cleanup must release every allocated instance.
  `tests/runner/test_native_terminal_start_error_payload.py::test_host_setup_error_surfaces_its_remedy`
  (plain `uv run pytest`) checks that a host without a usable tmux shows how
  to fix it, not a runner-log pointer.
- **`file-path-links`:**
  `tests/e2e_ui/shells/test_terminal_session_links.py::test_printed_workspace_file_path_opens_in_files_viewer`
- **`hidden-terminal`:**
  `tests/e2e_ui/chat/test_hidden_terminal_scrollbar.py::test_hidden_terminal_scrollbar_never_paints_over_foreground`
- **`dialog-routing`:**
  `tests/e2e_ui/chat/test_blocked_dialog_terminal_routing.py::test_chat_blocked_on_terminal_dialog_routes_user_to_terminal`
  injects the blocked event; it does not run a vendor CLI. The hidden-input-box
  hint is produced by
  `tests/e2e/test_claude_native_hidden_prompt_e2e.py::test_real_claude_dialog_opened_mid_reply_points_chat_at_terminal`
  (real Claude Code and tmux against a slow local Messages API; needs `claude`
  on `PATH`), with timing cases in `tests/runner/test_resource_registry.py`
  (`-k 'hidden_input_box or input_box_probe or queued_alert_delivery or
  input_box_in_another_mode'`), the pane matrix in
  `tests/harnesses/claude_native/test_claude_native_bridge.py`
  (`-k input_box_shown`), and the labels in `web/src/pages/ChatPage.test.ts` and
  `web/src/components/SessionStateBadge.test.tsx`.
  `tests/harnesses/claude_native/test_claude_native_copy_mode.py::test_message_leaves_detailed_transcript_before_pasting`
  checks a web send through a real tmux pane with a synthetic Claude composer.
  To verify with Claude Code, open Terminal, press Ctrl+O to show the detailed
  transcript, then send a follow-up from Chat. It should appear once and the
  terminal should return to its input box. Repeat with a model or effort change.
  For Claude's OSC
  working/blocked status with an attached or closed viewer and the flag-off
  fallback, use the [native working-status recipe](./native-harnesses.md#driving-it-with-the-repro-environment).
- **`side-chat-view`:** no e2e coverage; component test
  `web/src/shell/WorkspacePanel.test.tsx` ("side chat view mode"). Manually, in
  a Claude native session in Terminal view, start a side chat and send a
  question: expect its Workspace tab to show the side chat's own terminal, not
  the parent's. Switch to Chat and expect its chat with the draft kept.

For the desktop Close shortcut, open a shell tab in an ordinary session,
focus its terminal, and press Cmd/Ctrl+W. Confirm any terminal-close prompt;
only that tab should close. Cancel the prompt to keep the tab and session.
Repeat as a read-only viewer: the shortcut should leave the terminal open.
Cmd/Ctrl+Shift+W should close the window. Native accelerator delivery requires
an Electron run; component tests cover the selection and confirmation paths.

## Gotchas

- The terminal strip and the agent terminal behind the Chat/Terminal switcher
  are different surfaces. A reattach or reconnect fix must be checked on both.
- A host switch updates the host badge immediately. The badge changing is not
  proof the terminal reattached; look for the new host's terminal content.
- The ⌘/Ctrl+Alt chords use ⌘ on macOS and Ctrl elsewhere, and they match the
  physical key, so AltGr+T on an international layout must not open a shell.
- Key bindings added for scrollback can change how full-screen harness terminals
  behave. After a scrollback change, drive the harness terminal itself, not only
  a plain shell.
- Terminal output is drawn on a canvas, so page text searches do not see it.
  Use the tests' approach (the harness's own transcript or program input)
  instead of reading the page.
- "Starting up" and "stopped" look similar. Starting up offers no Resume action;
  stopped does. Wait past startup before calling a terminal stopped. A
  cloud-sandbox session stays in Starting up until its sandbox is ready, which
  can take minutes.
- Tests that need a harness-specific or opt-in environment skip quietly without
  it. Check that the test ran, not only that the suite passed.
