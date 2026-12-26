# Markdown file editor

Users read and edit Markdown files in the workspace viewer, search their text,
switch between Edit, Source, and Preview, and attach comments to selections.
This map defines the repeatable critical user journey (CUJ) for editor changes
and the recording protocol for comparing revisions.

## Sub-features

- `read`: headings, lists, tasks, tables, links, quotes, and fenced code render.
- `mermaid`: in Edit, a Mermaid block shows only its diagram. Its own
  Diagram/Source toggle (separate from the file's Source mode) adds the editable
  source above a live diagram. The source also shows while the block is empty or
  holds the caret, the current find match, or the active comment.
- `edit-save`: typing preserves the caret and autosave survives reopening.
- `link-edit`: in Edit, the toolbar's Link button or ⌘⇧U / Ctrl+Shift+U links
  the selected text, inserts a new link at the caret (with optional text), or
  edits or removes the link at the caret. Bare hosts get `https://`; disallowed
  schemes such as `javascript:` show an inline error.
- `find`: search finds edited content without typing into the document.
- `modes`: Edit, Source, and Preview retain the same saved content.
- `review`: selected text anchors a comment; an unsent draft remains editable.
  Preview accepts the same comments on rendered text, highlights existing
  ones, and activates a comment when its text is clicked.
- `copy`: copying in Edit pastes as Markdown into plain-text targets (inline
  Markdown for part of a block, the file's source for the whole document) and
  as formatting into rich-text targets. Preview still copies rendered text.
- `responsive`: desktop and mobile show the file and retain edits and drafts.
- `load`: fixed mixed-content documents expose parsing and rendering costs.
- `offline`: unsaved edits remain guarded when the workspace cannot save.
- `live-refresh`: an open file shows saves from other sessions and processes
  in place, keeping the caret; unsaved edits raise a conflict instead.
- `large-files`: Markdown up to 1 MiB opens in Edit, with the rich editor's
  offscreen blocks skipping layout; files above 1 MiB open directly in source.
  Truncated files stay read-only, with full-file download available.

## How to get to it (user POV)

- `files`: open a session's Workspace panel, select Files, then a Markdown file.
  Below edit access, and in a read-only sub-agent session (a Claude Code
  sub-agent, or a closed sub-agent other than a Codex side chat) even for its
  owner, the session's files open read-only.
- `changes`: select an existing changed Markdown file, then exit diff to edit it.
  Deleted files stay in diff; select another file to continue editing.
- `direct-link`: open a session URL with a selected Markdown file.
- `commenter`: open a session shared with you at Comment level (granted only
  while the server's `comment_sharing` is on), then a Markdown file. The file
  is read-only and never saves, but selected text takes comments, and you can
  edit or delete your own. Selected text in an HTML file's Preview or in a PDF
  also shows **Add comment**, as it does for an Editor.
- `project-files`: open Markdown from a project's Files or a ticket's uploaded
  files to view Preview or Source and comment with project permissions. Document
  editing is deferred; project files never mount the rich-text or code editor.
  Project document links and copied project comment links open the destination
  in the same viewer. A later-page comment link follows bounded continuation
  reads; Retry and Load more keep further pages reachable.
- Desktop with `workspace_direct_access` on, for a host on another machine:
  the first file opened may ask, in a native dialog, to read that host's files
  over SSH. "Not now" keeps reading through the server.
- `chat-link`: follow a Markdown file link in a message; a line citation opens
  Source at that line, rather than the rich editor, and a range (`:12-18`,
  `#L12-L18`) highlights every cited line. While the host is down, a link a
  listing already confirmed stays a link; an asleep sandbox's other recognized
  paths, absolute ones included on a cold load, stay clickable in the text
  colour until a listing confirms them. Right-clicking or long-pressing the
  link opens its menu. Markdown file links, outside-workspace ones included,
  retain the shared file actions where the window's file action host runs (the
  tabs sidebar): Open file at the cited line (only once the file is found), Copy
  path, Copy relative path for workspace paths, Copy link to file in a session
  for workspace files (not folders), and, in the desktop app, Show in Finder and
  Open in an editor. Rejected paths,
  and pages without a file action host (such as the approval page), offer only
  Copy path, which copies the path (absolute when the workspace root is known).
  Inline-code paths, file-tool headings, and paths in plain chat or tool output
  also offer only Copy path. Prose that only looks like a path (`and/or`, `1/2`,
  `/clear`, `Node.js`) and a right-click on a selection keep the native menu.
  Copying removes citation suffixes and leaves the file viewer closed.
- `tool-row`: click the path on an agent's Read, Write, or Edit row for a
  Markdown file, including one the agent just created; absolute paths open too.
- `agent-api`: ask the agent to use `ui_open_file` with a workspace-relative
  Markdown path, or call the [file-opening endpoint](../docs/agent-ui-api.md).
  Only current session viewers (the selected pane in grids) open the file;
  background requests are not replayed.
- `document-link`: click a web or relative file link directly in the editor;
  Alt-click or move the caret with the keyboard to edit it and use its link popup.
- `tabs-sidebar`: with `workspace_sidebar_v2` on, in a desktop app or desktop browser (not a
  touch client), file links, tool rows and `?file=` links open
  the file in its Files tab, at the cited line. A `?comment=` link opens the file
  at that comment's thread, a `?diff=1` link opens its diff in the Changes tab,
  and `?fullscreen=1` fills the window with the sidebar. The strip's All tabs list
  groups file tabs under **Files**, whose **Close all** (⌘K: **Close all file tabs**)
  keeps pinned tabs and asks once about unsaved edits; cancelling closes none. A file tab's
  breadcrumb lists each folder's files; picking one opens it in the same tab.
  A text file's **Show comments** lists its comments beside the editor. **Add comment** on a
  selection there, or in the Changes tab's uncommitted diff, opens them with a comment box on
  that selection; a previewed file takes the Changes selection in the app's viewer. A Commenter
  gets both **Add comment** actions, and a Viewer gets neither. In a text
  file's editor, while that box is open the editor is read-only, with a notice whose **Discard
  comment** drops the comment and unlocks it, and leaving the file with a typed comment asks
  **Unsent comment**: **Keep writing** stays, **Discard comment** leaves without it.
- `mobile`: use the session Files surface or a file link at a phone width.

## Driving it with the repro environment

Preconditions: follow the [Verify Omnigent skill](skills/verify-omnigent/SKILL.md).
Build the exact checkout and use its frozen dependency lock. The browser-contract
journeys below need no server: they run the production SPA with a sealed mock
backend, a fresh browser context, and a fixed Markdown fixture. Server-backed
journeys require an isolated verification instance.

### Standard comparison journey

`tests/browser_ui/files/test_markdown_editor_journey.py::test_markdown_editor_review_journey`
starts at `direct-link` and performs these actions in order:

1. Read the heading, ordered list, table, and original code block.
2. Create another Python code block and type two lines; verify the caret stays
   inside it. Change the original block's language with the pointer and the new
   block's language with the keyboard, then verify autosave submits the changes.
3. Reload and verify the edit and fence language are returned by the mock
   filesystem.
4. Find the edited text and verify exactly one match.
5. Switch through Source, Preview, and Edit, retaining the changed text.
6. Resize from desktop to phone and back, retaining the saved content.
7. Double-click "Review" in the first paragraph, verify the comment anchors to
   that word, and start an unsubmitted comment; end with its text focused.

The fixture is
[markdown_editor_journey.md](../tests/browser_ui/files/markdown_editor_journey.md).
The test fixes Chromium's viewport and recording size at 1600 x 1000, scale 1,
light color scheme, en-US, and UTC. Phone width is 390. Use the same test and
fixture revision on both builds. These actions exercise saved-content resizing;
they do not claim unsaved-draft preservation across a resize.

### Record before and after

Use separate worktrees and evidence directories for each revision. Apply only
the same CUJ test/fixture changes to older revisions that lack them. Rebuild each
SPA, use the same browser binary and machine, and run comparisons sequentially.
Run from each worktree root, changing only `CUJ_EVIDENCE` between runs:

```sh
CUJ_EVIDENCE=/tmp/markdown-editor-cuj/before
mkdir -p "$CUJ_EVIDENCE"
git rev-parse HEAD > "$CUJ_EVIDENCE/revision.txt"
git diff --binary > "$CUJ_EVIDENCE/working-tree.patch"
sha256sum pnpm-lock.yaml tests/browser_ui/files/markdown_editor_journey.md \
  tests/browser_ui/files/test_markdown_editor_journey.py \
  > "$CUJ_EVIDENCE/inputs.sha256"
pnpm --filter web run build
uv run --no-sync pytest \
  tests/browser_ui/files/test_markdown_editor_journey.py::test_markdown_editor_review_journey \
  --browser-ui-skip-build --browser=chromium --video=on --slowmo=250 \
  --screenshot=on --tracing=on --reruns=0 --output="$CUJ_EVIDENCE/review"
uv run --no-sync pytest \
  tests/browser_ui/files/test_markdown_editor_journey.py::test_markdown_editor_load_journey \
  --browser-ui-skip-build --browser=chromium --video=on \
  --screenshot=on --reruns=0 --output="$CUJ_EVIDENCE/load"
```

Use `after` for the candidate. Compare corresponding clips at normal playback
speed; preserve the waiting period when the UI stalls. Do not splice out waits
or use the deliberately slowed review clip as a performance measurement.
Attach the videos to the PR with `gh pr edit --attach`, identifying the revision,
entry point, fixture, and whether APIs were mocked. Keep artifacts out of Git.

`test_markdown_editor_load_journey` repeats the same fixture to roughly 64 and
256 KiB. Each test writes `markdown-load.json` beside its recording: fixture hash,
actual bytes, browser version, viewport, editor count, selection-read count,
longest main-thread task, and navigation-to-ready time through two animation
frames. Readiness waits directly for the visible editor's terminal marker;
locator assertions can build a full accessibility snapshot and inflate timings.
Results carry `readiness_probe: terminal-marker`; older results without this
field include assertion overhead and must be remeasured for comparisons.
The load runs use real time and no slow-motion or simulated clock.
Report repeated samples for performance decisions; a single video is illustrative.
These runs do not cover every Markdown shape or establish the limits for every machine.

### Complementary correctness journeys

- `files`, `read`, and `modes`:
  `tests/e2e_ui/files/test_markdown_rich_rendering.py::test_markdown_renders_rich_constructs_and_source_toggle`
  opens from Files and checks rich constructs, reflow, copying, and Source.
- `files`, oversized read-only content:
  `tests/e2e_ui/files/test_right_panel.py::test_file_viewer_download_saves_the_complete_file`
  includes a single-line Markdown file beyond the server read cap. Its loaded
  prefix must render read-only, and downloading must preserve the entire file.
- `direct-link`, `large-files`, `edit-save`:
  `tests/e2e_ui/files/test_file_autosave.py::test_large_markdown_source_autosaves`
  opens a 512 KiB file in Preview, chooses Edit, edits it in source, verifies
  every saved byte through the real server, finds its final line, and shrinks it
  below the limit. Source stays mounted until reload, which then restores the
  rich editor.
- `chat-link`, `large-files`, `mobile`:
  `tests/browser_ui/files/test_file_line_navigation.py::test_large_markdown_citation_and_unsaved_resize`
  opens in Preview, follows a final-line citation into source, rejects saves, and
  preserves the unsaved source editor through phone/desktop resizing and the
  mobile close guard.
- `direct-link`, `edit-save`:
  `tests/e2e_ui/files/test_file_autosave.py::test_markdown_edit_autosaves`
  confirms the edit, undo, and redo through fresh filesystem API reads from
  the real server, then reloads the saved edit.
- `direct-link`, `live-refresh`:
  `tests/e2e_ui/files/test_file_autosave.py::test_open_markdown_follows_other_writers`
  leaves an idle session's editor open while another process replaces the file
  and another session saves it. Both edits appear without a reload, and typing
  at the parked caret saves beside them. With saves failing, a later external
  change raises the conflict instead of replacing unsaved text, and Keep mine
  saves it. Edits typed during a save, the pre-save conflict check, undo, and
  caret mapping are covered by component tests
  (`MarkdownRichTextViewer.integration.test.tsx`,
  `MonacoCodeEditor.autosave.test.tsx`, `TipTapEditorHelpers.test.ts`).
- `commenter`, `review`: no browser run opens Markdown as a Commenter.
  `tests/e2e_ui/collaboration/test_comment_permission_level.py::test_commenter_can_review_but_not_drive_the_agent`
  comments as a Commenter, then edits and deletes only that comment, on a code
  file. For Markdown, `web/src/shell/MarkdownCommentPlugin.test.tsx` offers Add
  comment on a selection only when the viewer can comment. Manually open a
  Markdown file as a Commenter: it stays read-only and never saves, and selected
  text takes a comment that you can then edit and delete. Manually select text
  as a Commenter in an HTML file's Preview and in a PDF too: each shows
  **Add comment**. `web/src/shell/workspaceTabs/WorkspaceTabsPanel.test.tsx` hands a
  Commenter's **Add comment** in the Changes tab to the file tab, and offers
  none to a Viewer.
- `files`, `review`:
  `tests/e2e_ui/comments/test_markdown_editor_comments.py::test_markdown_rich_text_editor_add_comment`
  submits a comment and checks its stored anchor. The heading variant is
  `tests/e2e_ui/comments/test_markdown_editor_comments.py::test_heading_text_anchor_content_excludes_prefix`.
  `tests/e2e_ui/comments/test_markdown_editor_comments.py::test_repeated_word_keeps_selected_occurrence_after_reopen`
  checks exact raw endpoints and the highlighted occurrence after save/reopen,
  including a word split across formatting beside a hidden URL and a plain copy,
  a bold word in an ordered-list parent followed by a nested ordered list,
  and a repeated bold word outside a table containing an escaped pipe.
  `tests/e2e_ui/comments/test_markdown_preview_comments.py` drags across
  rendered text spanning bold markup in Preview, saves a comment, checks its raw
  range and painted highlight, and finds it in Edit; it also clicks a highlight
  to activate its card. `web/src/shell/MarkdownPreviewComments.test.tsx` holds
  the rendered-to-source mapping matrix.
  `tests/e2e_ui/comments/test_markdown_editor_comments.py::test_mixed_structures_accumulated_comments_after_autosave`
  edits the mixed fixture, waits for real autosave, then comments on every
  duplicate through the UI, selecting the nested-list parent last. It checks
  persisted raw endpoints and every highlight again after a full page reload.
  This covers accumulated decorations and serialization, unlike single-comment
  tests or parser-only input matrices.
  `tests/browser_ui/files/test_markdown_editor_journey.py::test_markdown_comment_boundary_save_reload`
  checks raw endpoints and highlights after saving/reloading selections ending
  on a CRLF soft break, hard break, or image next to duplicate text.
  `test_markdown_existing_comment_after_autosave` checks an existing highlight
  before clicking it or adding another comment.
  `test_markdown_source_comment_after_external_edit` reloads externally changed
  text and checks Source-mode ranges with formatting retained or removed.
  These browser-contract cases reuse the file journey's mock backend; they do
  not establish server persistence. Parser input matrices remain in unit tests.
- `agent-api`, desktop and phone-sized browser:
  `tests/e2e_ui/files/test_right_panel.py::test_agent_opens_workspace_file`
  drives a scripted agent tool call through the runner, server and stream into
  the real file viewer. Grid targeting and dirty-navigation guards are covered
  by `web/src/grid/GridSessionPane.test.tsx`; native app/device runs remain manual.
- `document-link`:
  `tests/e2e_ui/files/test_markdown_editor_link_popup.py::test_editor_links_open_with_one_click`
  opens a table's web link and a relative file link with one desktop click or
  phone-width tap, preserves drag selection, and checks the source is unchanged.
  `tests/e2e_ui/files/test_markdown_editor_link_popup.py::test_editor_link_popup_opens_relative_link_from_keyboard`
  uses Alt-click to place the caret, then opens a relative file from the
  keyboard-accessible link popup.
- `link-edit`: `tests/e2e_ui/files/test_markdown_editor_link_insert.py` links
  selected text from the toolbar and from ⌘⇧U / Ctrl+Shift+U, inserts a link at
  the caret, and edits then removes a link, checking each saved file. URL
  completion, rejected schemes and the form's states are unit tests in
  `web/src/shell/markdownLinkEdit.test.ts` and `MarkdownLinkEditor.test.tsx`.
- `chat-link`, `offline`:
  `tests/browser_ui/files/test_file_line_navigation.py::test_citation_preserves_offline_markdown_draft_with_diff_preference`
  exercises a citation, offline editing, and the dirty-navigation guard. Its
  health polling uses simulated time; it is not a performance sample.
- `chat-link` menu: in `web/src/components/blocks/ChatMarkdown.fileLinks.test.tsx`,
  the "copying a file link's path" and "a file link's menu with the tabs sidebar"
  tests cover the shared workspace markdown actions and the Copy path fallback.
  The "file path menus across chat output" tests cover Copy path-only menus for
  new output surfaces and outside-workspace paths, including verified files.
  `tests/e2e_ui/chat/test_citation_link_reveals_cited_line.py::test_chat_file_link_menu_opens_the_cited_line_and_copies_paths`
  copies both paths and opens the cited line with the tabs sidebar on. Manually
  long-press a link in the mobile apps and right-click one in the desktop app;
  copying shouldn't open the file.
- `changes`: manually open Markdown from Changes, exit diff, edit and save,
  then re-enter diff and verify the saved edit. The standard CUJ starts from a
  direct link; it does not establish this entry point's correctness.
- `mobile`, unsaved `responsive`: record starting at both desktop and phone
  widths. Create an unsent comment, resize in both directions, and verify its
  text, focus, and selection. Repeat with an offline edit and the mobile Back
  dirty guard. These are separate from the saved-content resize above; the
  automated regressions are in https://github.com/omnigent-ai/omnigent/pull/10715.

Record the server-backed tests through `verify-env run`, using `--ui-skip-build`,
`--video=on`, `--slowmo=250`, `--screenshot=on`, and `--reruns=0`. Keep each test's
fixture and viewport unchanged between revisions. List any entry point not run
instead of treating one comparison clip as complete feature verification.

## Gotchas

- Comment offsets remain raw-source ranges; the quote is rendered text. A
  selection such as `wo**rd**` can span markup, and its minimal source range
  ends at the last selected character, before the closing `**`. Comments whose
  raw ranges span markup are remapped through the same parser in Edit, Source,
  and Diff views,
  preferring an exact stored range, then the closest verified source occurrence.
  Unsupported or oversized documents retain stored ranges in Source mode.
  If the remapping module cannot load, Source and Diff use the legacy text search.
  Equal-length source ranges still use legacy search after external edits,
  including selections entirely inside bold or italic delimiters.
  This does not repair previously mis-saved offsets or guarantee tracking
  through arbitrary subsequent edits.
- Older clients can display a formatted comment on a plain literal copy.
  Refresh those tabs to load the source-map behavior; this display difference
  does not overwrite the comment's saved offsets.
- The large-file limits use UTF-8 bytes, not JavaScript string length. Up to
  1 MiB Markdown opens in Edit regardless of the saved view preference, and a
  Preview or Source pick applies to that visit only. Above 1 MiB it opens in source
  with no mode picker; a comment link or line citation also opens source. Truncated
  files open read-only in Edit when within 1 MiB, and in source (read-only) above it.
  The routing stays fixed
  for that file visit so an autosave cannot replace an editor with newer unsaved
  edits. Reopen another file and return, or reload, to reassess. This is an
  initial-load guard, not a live cap on edits or external updates.
- The large-file Preview reuses its rendered tree across re-renders, skips
  raw-HTML parsing when the document has none, and skips layout of off-screen
  blocks; a single paragraph spanning tens of thousands of lines still parses
  slowly in GFM.
- Preview comments come from rendered text spans tagged with raw-source
  offsets. Math, Mermaid, images, and generated alert titles cannot anchor a
  comment. Large-file Preview skips the tagging and keeps the switch-to-edit hint.
- File editing uses TipTap. Chat Markdown, read-only Preview, and Source use
  different rendering paths; speeding up one does not validate the others.
- Task-list tokenization and table-start detection bound the source passed to
  TipTap 3.31.4. `web/src/shell/tiptapBoundedTokenizers.test.ts` checks upstream
  token compatibility and line-splitting volume using the CUJ fixture. Remove
  these bounds when upstream avoids the repeated whole-remainder scans.
- Footnote references (`[^1]`) render as superscripts when the file defines
  them, and definition lines as read-only source text; edit definitions in
  Source. Typing, pasting or Enter over a selected footnote keeps it;
  Backspace or Delete removes it. Saves keep footnotes and the final newline,
  except a reference inside bold or italic moves just outside those marks;
  reference syntax in link text stays literal, so the link is kept.
- The link shortcut is ⌘⇧U / Ctrl+Shift+U because ⌘K opens the command
  palette. Linux IBus may claim Ctrl+Shift+U for Unicode input; the toolbar
  button still works there.
- Reference-style links (`[text][label]`, `[text][]`, `[text]`) save in that
  form while their URL, title and label still match a definition; otherwise
  they save inline. Link definition lines show read-only, like footnotes.
- Raw HTML blocks (`<div align>`, `<details>`, comments) save byte-for-byte
  and show only their text, read-only, with a `<summary>` as a dim `▸` line;
  comments and bare wrapper tags show nothing. Edit their markup in Source.
- Saves write top-level blocks the user did not change from the file's source,
  byte-for-byte; only edited blocks are re-serialized, so an edit inside a list
  or table rewrites that whole list or table. Changed definitions, or a kept
  block that would read differently beside its new neighbour (indented code
  after a list, an unclosed fence), re-serialize the whole file, so an unrelated
  block's syntax can still change after a deletion. An edited block is separated from
  its neighbours by exactly one blank line. `web/src/shell/markdownSourceBlocks.ts`.
- Ordered-list continuation lines are realigned to the item's content column
  before tokenizing, and code blocks accept fences indented up to three spaces.
  `web/src/shell/tiptapOrderedList.test.ts` checks list extents against
  upstream. Remove each workaround once upstream TipTap parses that shape.
- Load measurements do not establish typing latency. Dirty detection compares
  immutable editor documents; autosave writes edited blocks only.
  Changes that serialize identically become clean when autosave checks them.
- Setext-heading detection uses a line scanner with marked 17 interruption
  rules. Compatibility tests compare it with upstream; remove the workaround
  when upstream handles long lines without exhausting the regex stack.
- Browser-contract saves update an in-memory mock filesystem. A successful
  reload there does not prove server/runner persistence or external-file edits.
- Live refresh polls only an on-screen UTF-8 file up to 256 KiB, every two
  seconds; hidden browser tabs pause. Larger and binary files, and the diff
  view, refresh when shown again or when the session finishes a turn.
- Every autosave re-reads the file first and raises the conflict if another
  writer changed it. Saves are still last-writer-wins: a write landing between
  that read and the save can be overwritten.
- A failed refresh keeps the last loaded content, shows a notice, and re-checks
  every 30 seconds; saving a file that was deleted meanwhile recreates it.
- An external update replaces the document as `setContent` would, maps the
  caret through the changed range, and clears undo history, as Monaco does. A
  caret inside that range, or between separately changed regions, moves to its
  end. Monaco keeps the caret's line and column instead of mapping it.
- Desktop and mobile can have hidden viewer instances on older revisions.
  Interact with the visible viewer and report total editor count separately.
- Resizing saved content is not evidence that unsaved edits or comments survive.
- A phone-sized Chromium viewport is not native iOS keyboard, Safari, touch,
  or Android verification. Record those gaps explicitly when relevant.
- The 64/256 KiB probes are report-only. Readiness checks can fail, but there is
  no machine-dependent latency assertion and no silent plain-text fallback.
