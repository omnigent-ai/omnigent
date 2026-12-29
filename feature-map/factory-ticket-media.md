# Factory tickets, priority and media

Create tickets beside the board and include image or video context in their
descriptions and comments, with recoverable drafts and authenticated previews.

API and agent-tool creation accept an optional `external_ref` HTTP or HTTPS URL, up to
2,048 characters: `{"title":"Investigate the report","external_ref":"https://tracker.example.test/issues/7"}`.
The ticket's activity shows it as an external link; each create still files a new ticket.

## Sub-features

- `inline-creation`: Header and empty-lane New ticket actions open one panel beside
  the mounted board (`ticket=new`). Expand, restore, close and phone layouts use
  the existing ticket layout. Files and Config URL state remains available on close.
- `media-editors`: Creation, description edits and comments accept picked, pasted
  or dropped images, supported videos and Markdown or plain-text files. Uploads use
  the existing Factory file routes and size caps. Images and videos insert inline
  media references; text files insert a link named after the file, which opens the
  shared file viewer and is not inlined. Draft file chips open that viewer, and so do
  posted text-file links in descriptions and comments. Text files are capped at 10 MB
  in the picker, as on the server. Uploaded references live in the existing
  text drafts; pending selections can be cancelled and failed selections retried or
  removed across panel navigation. Cancelled late responses never insert a draft link.
- `authenticated-previews`: Ticket Markdown and draft previews resolve only this
  project's Factory files. Metadata and content reads retain project permissions;
  image decoding uses the existing safe image loader and video uses controls.
- `agent-images`: Agents attach workspace PNG, JPEG, GIF or WebP images to a ticket.
  The server checks the bytes, and the agent's image output previews inline on the ticket.
- `recovery`: Pending or failed uploads block submission, including command-enter.
  Save failures preserve text and media links. Retrying a save does not reupload
  media or create an extra ticket. Removing a reference does not delete a file
  that another draft or comment may still use. Refused ticket/project reads drop
  the matching draft scope, including outstanding media selections.
- `completed-result`: Completed tickets show their current final update below the
  description, with loading, absent, unavailable and retry states; reopening hides it.
- `chat-ticket-references`: Assistant replies in main and side chats link ticket
  references to that session's Factory project, with summaries on hover or focus.
  Other chats, user messages, code, authored links and URL text stay unchanged.

- `priority`: Ticket properties show and edit priority; board cards show its icon and
  the board’s Sort menu orders ungrouped stage lanes by priority.

## How to get to it (user POV)

Open a Factory project as an Editor and choose New ticket from the header or an
empty stage lane. Add a title, description
and media, then Create ticket. On an existing ticket, choose the pencil beside the
title in the ticket body to edit it in place, with ✓ and ✕ at the field's end.
Leaving the field or pressing Enter saves; Escape or ✕ cancels, and focus returns to
the pencil. Choose Edit description to edit the description. The title in the
compact top bar is read-only. You can also use the comment composer. Viewers can read existing media but cannot upload or edit.
Uploaded files also open in the shared viewer from the project's Files view or a
ticket's Attachments section. Its hosted URL uses `?artifact=<file-id>` and retains
`ticket=<ticket-id>` for a ticket upload. In the viewer, File actions → Copy link
to file copies that URL, and Open in new tab opens the hosted viewer in a new
browser tab.

Agents use `sys_files_upload` with a workspace-relative `path`, `factory_project_id`
and `factory_ticket_id` together. The upload uses the versioned image route,
`POST /v1/projects/{project_id}/tickets/{ticket_id}/attachments/images/v1`, and returns
a file ID, URL and image Markdown for a description or comment. Uploading alone
records the image as a ticket output.
An agent's non-image file output or saved link shows in the ticket's activity as a
row named by its title, or its filename, that opens the file in the shared viewer.
In ticket activity, a comment's ordinary Markdown link to one of the project's files
opens the same viewer. Modified and middle clicks keep the browser default; links in descriptions are unchanged.

### Ticket priority

On a server that returns ticket priority, open a card or a direct ticket link.
Editors can click the priority chip. P works only within the ticket panel or
when focus is on the page body, outside text fields and other menus.
Filter “Change priority to…” by name, then choose No priority, Urgent, High, Medium
or Low. The number keys 0–4 choose those levels even while the filter has focus;
0 clears priority. Readers see the chip without an editor. Tickets without the
priority field show no chip or picker.

Cards show a priority icon except for No priority. In the board controls beside
Filter and Group, choose Sort → Priority: Urgent, High, Medium, Low, then none,
newest first within each level. Clear Kind, Owner and Needs filters and grouping to
use Priority; the menu explains when it is unavailable. Default restores the existing order.
Sort appears once a loaded ticket has shown priority support. When filters match no tickets, Sort stays available if an earlier load for this project and viewer showed support.
An initially empty board cannot discover support. Once seen, support stays available
for the same server, project and viewer. If a Priority response omits a valid level
on any ticket, or a Priority continuation returns a malformed-cursor 400, the board
returns to Default. It cancels and removes the Priority pages, then reads a fresh
first page and ordinary unread markers for each open lane. Other errors keep the
existing retry policy. Default stays selected through later refreshes, including
after a rollback; choose Priority again to retry. An empty page without a cursor
does not reveal server support and does not trigger a reset. Search keeps its
existing ordering. Changing sorts shows the usual lane loading state and starts a
fresh first page.

### Completed-ticket final update

From the project's Board, select a completed ticket's card to open its panel.
When the board groups end stages in a folded **Finished** strip, open that strip
first. Alternatively, open the direct link,
`/projects/<project-name>?ticket=<ticket-id>`, or a ticket's short link,
`/projects/<project-id>/T-<number>`. A short link finds the ticket by its number in
that project, then opens the same panel; an unknown number, a ticket you can't read
or a server without Factory shows a not-found page. **Copy link** copies the short
link, and the number button copies `T-<number>` as a rich-text link to it; a ticket
without a number still copies the direct link. Board search results, related-ticket
links, ticket links in Files and ticket links in Factory chat cards (router
activity, comments routed to a role or relayed in review, and a ticket handed
to the Reviewer as **Ready for review**) open the same panel. Chat card links retain the project ID so projects with the same
name open the correct board and ticket. For a completed ticket,
each entry point shows the latest final update directly below the description.
It includes the full Markdown, timestamp and authenticated project
images or videos. File links use the author's readable session, falling back to
the project's readable Lead session. The section does not answer an open question
or clear an unsent draft.

The pin belongs to the current completion: reopening hides it, and completing the
ticket again requires a final update for that interval. Reclassifying a retained
stage as active hides the pin; restoring identical completion settings restores
the same result. The settings response and final-result read share the server's
completion fingerprint, so old responses cannot restore a stale pin.

A missing final is reported as absent. Truncated or unreadable history is reported
as unavailable, since damaged activity may hide a reopening boundary. Temporary
errors allow retry after the server's delay. Choose **Try again** in the Final
update section to retry; a settings mismatch also refreshes project settings,
while keeping the open question and drafts. Older settings responses without the
fingerprint omit this optional section and keep the ordinary panel available.

### Chat ticket references

In main and side chats, `T-<number>` in an assistant message links to the session's
Factory project. Hover or keyboard focus loads the ticket's title, stage and
assignee. A normal click or Enter waits for the lookup before opening the ticket.
Modified and middle clicks before the summary loads do nothing; after the lookup
finishes they use the browser's normal behavior. An unknown
number says `No ticket T-<number> in this project` and stays in the chat. Other
chats and user messages keep plain references. Code, authored links and URL text
stay unchanged.

Switching routes, closing the message or activating another ticket in any chat
pane on screen cancels the older pending navigation. Repeated clicks during a
lookup create one history entry.

## Driving it with the repro environment

Preconditions: a Factory project with Editor access, and supported images or short
videos under 50 MB. Reuse the existing project's ticket when verifying edits.

### Chat ticket references

1. In a Factory project's main or side chat, find an assistant reply mentioning
   an existing ticket, such as `T-1`. Hover or focus it to see the title, stage and
   assignee, then activate it to open the ticket. Press Back once to return.
2. Find a reference to an unused number, such as `T-9`. Its summary says
   `No ticket T-9 in this project`, and activating it keeps the chat open.
3. In the browser's network tools, temporarily block the ticket-number request
   for a reference whose summary has not loaded. Focus it to see
   `Could not load ticket summary`; activation still opens the board. Unblock the
   request, then close and reopen its tooltip to load the summary.

### Ticket creation and media

- `web/src/projectHome/FactoryTicketBoard.test.tsx`: Existing inline creation,
  draft, permissions and navigation scenarios, plus the three-editor media matrix.
- `web/src/projectHome/factoryTicketMediaFormat.test.ts`: Type/size validation and
  Markdown references, including code literals and project boundaries.
- `tests/server/routes/test_factory_file_routes.py`: Existing upload validation
  and attachment scenarios cover bounded video, permission checks and safe download headers.
- `tests/server/routes/test_factory_agent_images.py`: Agent workspace uploads cover
  detected image types, ticket outputs, permissions and refusal on older servers.
- Real server: attach an image and a short video in the inline panel, save it,
  edit the description and comment with media; reload and verify both previews.

For `priority`, run `FactorySmokeJourneys.test.tsx`, `FactoryTicketCardStatus.test.tsx`
and `FactoryTicketGroups.test.tsx`. With `just dev ui --server <url>`, open a ticket
on a priority-capable server, choose each level and clear it with 0. Verify the
current level with a screen reader, then switch Sort between Priority and Default
on the plain board. Verify that Kind, Owner and Needs filters and Owner or Kind grouping
disable Priority with a reason, and that clearing them restores it. Readers cannot edit; old
servers show no ticket priority chip. An older server's first load offers no
Priority sorting; observed support stays latched until the server, project or viewer changes or the board remounts.
The sorting journeys also exercise older replicas that ignore the order parameter
and return newest-first cursors. Verify that a downgrade selects Default once,
including when it happens on a continuation, and that later refreshes stay on
Default until Priority is explicitly selected again.

For `completed-result`, use a disposable ticket in a project with an active stage
and at least two end stages so one can be reclassified without removing the last:

1. Move the ticket into Done with its Stage selector. Post the following text with
   the ticket-comment tool using `final: true`:

   > Release verified. The completed ticket now shows its final update beneath
   > the description. Reopening hides it, while existing questions and unsent
   > drafts remain available. The checks passed, and there are no unresolved
   > issues for this verification.

   Open the **Finished** strip, select its board card and confirm that Final update
   shows the entire quoted message and a timestamp below the description. Open its
   direct link in another tab and confirm the same result.

2. Choose Reopen on the ticket. Confirm that Final update disappears, while
   any open question and unsent draft remain. Move it to Done again: it now says
   no final has been posted for this completion. Post a new final update and
   confirm that the new text replaces the old completion's result.
3. Keep the completed ticket open. In another tab, open **Edit stages**, make
   its Done stage active and save. Reload the ticket tab: the pin
   disappears. Restore Done as an end stage and reload the ticket tab again:
   the same final returns. Reloading gets fresh settings; it does not exercise
   recovery from stale cached settings.
4. For deterministic stale-settings recovery, run this existing component journey
   from `web/`: `pnpm exec vitest run src/projectHome/FactoryTicketBoard.test.tsx -t ticket-reopen`.
   It retains old cached settings, serves a newer result fingerprint, then chooses
   **Try again** in Final update and verifies the result returns with drafts intact.
   This journey is the evidence for that timing-sensitive recovery branch.

The pinned-result journey in `web/src/projectHome/FactoryTicketBoard.test.tsx`
covers direct-link opening, these lifecycle/settings states, author-session
navigation, late responses, questions and drafts. Its scenario
"names ticket %s and preserves navigation through expansion" covers ordinary card
navigation. The completed-card route to Final update is covered by manual step 1;
search results, related tickets and Files links lead to the same panel.
`test_pinned_result_read_grid` in `tests/factory/test_ticket_journeys.py` covers the bounded read, current completion
interval, encrypted history and query budget.

## Gotchas

Ticket summaries are cached while the chat's message content stays mounted;
empty or loading views can reset that cache. A temporary lookup failure still
allows navigation, and reopening its tooltip retries the summary.

Each file is capped at 50 MB; descriptions remain 3000 characters and comments
2000, including Markdown references. Media picked before a ticket exists is saved
in the project's Files and referenced by its description. Uploading does not
create a ticket. Failed local selections survive panel navigation in the same
window/query client; after a full reload they must be selected again. Completed
uploads remain recoverable as saved draft links. Shared chat upload policy and
Factory activation are unchanged.
Older servers without the versioned image route refuse agent image uploads; the
tool does not fall back to a session upload or the ordinary attachment route.
