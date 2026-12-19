# Factory project Summary

Factory projects with beta availability show a Board / Summary switch. Summary
puts spend allocations, activity insights and pull request metrics in the main
project area, with section navigation beside the content on wide layouts and
above it on narrow layouts.
The section links, rounded cards, tinted icons and inset metric cells follow
the ticket-board prototype's Summary styles using the app's theme colors.

## Sub-features

- `navigation`: Board / Summary and section links preserve URL state, support
  direct links and keep the spend window and dimension when switching.
  The Team and Files tools open and close independently of the selected Board /
  Summary tab.
  View switches retain an open ticket and role chat. Summary can read beside a
  desktop ticket; its reads pause when an open panel covers it on a phone.
  Entering a ticket query in Summary opens Board search, preserving the query,
  remembered Summary section and unrelated URL parameters.
- `lazy-reads`: Only the selected Summary section starts reads; hidden insights
  stop polling. Files covering Summary on a phone also pauses its reads without
  losing section controls. Factory and beta availability still gate the entire view.
- `spend-breakdown`: A 7/30-day Window selects saved approximate allocations by
  role or ticket, with actual snapshot dates and as-of time, generation totals
  and unattributed amounts kept separate from loaded rows. Load more reads one
  bounded page, including empty continuation pages. Expired cursors offer Restart
  from first page. Role names
  come from one bounded identities read; missing/retired names use IDs. Only
  Editors can manually Build/Continue; opening the section never starts a build.
  A build-only 403 reports the rejected action while preserving readable tables.
- `insights`: Seven days including today in UTC, collected event counts, partial
  collection notices, empty state and explicit retry after errors.
- `pull-requests`: Recorded merged PRs and separate commit reports, pagination,
  snapshot consistency and explicit Editor-only Rebuild / Continue rebuild. One click
  runs bounded steps until done, 30 steps or 90 seconds; Stop ends it and cancels any request still pending.
- `refusal`: Denied reads hide cached section data, explain that the section is
  unavailable and stop further reads. Switching sections or Board / Summary
  does not restart refused reads.

## How to get to it (user POV)

- Open a Factory project with beta availability and choose Summary. Spend breakdown
  opens by default; choose Insights or Pull requests in Summary sections.
- Open a project URL with `tab=summary` and optional `section=spend`,
  `section=insights` or `section=prs`. Unknown sections fall back to Spend breakdown.
- On a phone, choose Summary, tap the search button (labeled **Search tickets**),
  and enter a query to open matching Board results. Returning to Summary keeps
  its remembered section.
- Choose Board to return to tickets. Summary remembers its section in the URL.

## Driving it with the repro environment

Preconditions: A Factory-enabled server and a project with beta availability;
Viewers can read, while Editors can explicitly rebuild recorded PR lists and spend allocations.

- Navigation and direct entry: `web/src/projectHome/FactoryTicketBoard.test.tsx`
  covers lazy section reads, retained spend controls, URL state, Viewer/Editor
  controls, insight polling/refusal and feature gates.
- Spend breakdown: `web/src/projectHome/FactoryProjectSpendBreakdown.test.tsx`
  covers bounded pages, cursor recovery, manual builds, persistent read
  refusals and unavailable snapshots.
- Pull requests: `web/src/projectHome/FactoryProjectPrMetrics.test.tsx` covers
  pagination, snapshot replacement, refusal races and bounded rebuild controls.
- In the full styled app against a real backend, choose Summary and visit all
  sections. Change the spend window and dimension, then switch sections and
  back; both selections remain. Reload a section link to confirm
  it opens directly. At a narrow window width, navigation stays above content.

## Gotchas

- Summary reads recorded data; opening a section does not rebuild PR metrics or spend allocations.
- Insights include today in UTC. Commit counts are
  separate caller-reported records and are not attributed to individual PRs.
- After access is restored, reload the page to check again. Insights also
  checks again when the project view is unmounted and reopened; spend and PR
  refusals persist for the lifetime of the page's per-project cache.
- Spend opens from the project title row on desktop and the board controls row
  on phones. Spend breakdown read refusals persist across window changes;
  a build-only 403 does not revoke readable snapshots.
