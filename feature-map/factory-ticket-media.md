# Factory inline ticket creation and media

Create tickets beside the board and include image or video context in their
descriptions and comments, with recoverable drafts and authenticated previews.

## Sub-features

- `inline-creation`: Header and empty-lane New ticket actions open one panel beside
  the mounted board (`ticket=new`). Expand, restore, close and phone layouts use
  the existing ticket layout. Files and Summary URL state remains available on close.
- `media-editors`: Creation, description edits and comments accept picked, pasted
  or dropped images and supported videos. Uploads use the existing Factory file
  routes and size caps. Uploaded references live in the existing text drafts;
  pending selections can be cancelled and failed selections retried or removed
  across panel navigation. Cancelled late responses never insert a draft link.
- `authenticated-previews`: Ticket Markdown and draft previews resolve only this
  project's Factory files. Metadata and content reads retain project permissions;
  image decoding uses the existing safe image loader and video uses controls.
- `recovery`: Pending or failed uploads block submission, including command-enter.
  Save failures preserve text and media links. Retrying a save does not reupload
  media or create an extra ticket. Removing a reference does not delete a file
  that another draft or comment may still use. Refused ticket/project reads drop
  the matching draft scope, including outstanding media selections.

## How to get to it (user POV)

Open a Factory project as an Editor and choose New ticket from the header or an
empty stage lane. Add a title, description
and media, then Create ticket. On an existing ticket choose Edit description or
use the comment composer. Viewers can read existing media but cannot upload.
Videos also open from the project's Files view using its existing file viewer.

### Completed-ticket final update

Open a completed ticket to read its latest final update directly below the
description. It includes the full Markdown, timestamp and authenticated project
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

The pinned-result component journey in `FactoryTicketBoard.test.tsx` covers these
states, author-session navigation, late responses, open questions and drafts.
`test_pinned_result_read_grid` in `tests/factory/test_ticket_journeys.py` covers the
bounded read, current completion interval, encrypted history and query budget.

## Driving it with the repro environment

Preconditions: a Factory project with Editor access, and supported images or short
videos under 50 MB. Reuse the existing project's ticket when verifying edits.

- `web/src/projectHome/FactoryTicketBoard.test.tsx`: Existing inline creation,
  draft, permissions and navigation scenarios, plus the three-editor media matrix.
- `web/src/projectHome/factoryTicketMediaFormat.test.ts`: Type/size validation and
  Markdown references, including code literals and project boundaries.
- `tests/server/routes/test_factory_file_routes.py`: Existing upload validation
  and attachment scenarios cover bounded video, permission checks and safe download headers.
- Real server: attach an image and a short video in the inline panel, save it,
  edit the description and comment with media; reload and verify both previews.

## Gotchas

Each file is capped at 50 MB; descriptions remain 3000 characters and comments
2000, including Markdown references. Media picked before a ticket exists is saved
in the project's Files and referenced by its description. Uploading does not
create a ticket. Failed local selections survive panel navigation in the same
window/query client; after a full reload they must be selected again. Completed
uploads remain recoverable as saved draft links. Shared chat upload policy and
Factory activation are unchanged.
