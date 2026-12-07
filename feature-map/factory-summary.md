# Factory project Summary

Factory projects with beta availability show a Board / Summary switch. Summary
puts recorded KPI values, activity insights and pull request metrics in the main
project area, with section navigation beside the content on wide layouts and
above it on narrow layouts.
The section links, rounded cards, tinted icons and inset metric cells follow
the ticket-board prototype's Summary styles using the app's theme colors.

## Sub-features

- `navigation`: Board / Summary and section links preserve URL state, support
  direct links and keep the KPI window and expanded daily values when switching.
  Files opens and closes independently of the selected Board / Summary tab.
  View switches retain an open ticket and role chat. Summary can read beside a
  desktop ticket; its reads pause when an open panel covers it on a phone.
  Entering a ticket query in Summary opens Board search, preserving the query,
  remembered Summary section and unrelated URL parameters.
- `lazy-reads`: Only the selected Summary section starts reads; hidden insights
  stop polling. Files covering Summary on a phone also pauses its reads without
  losing section controls. Factory and beta availability still gate the entire view.
- `kpis`: Seven or thirty completed UTC days, daily details, target comparisons,
  refresh, partial results and unavailable or unreadable definitions. **KPI definitions**
  opens the saved targets; only the owner can add or edit up to six definitions.
  Shared Viewers and Managers can read them. Reads start only when that dialog
  opens from the visible KPI section; leaving the section closes the dialog
  while keeping its draft. Saving or explicitly reloading definitions refreshes
  the visible values without changing the selected window.
- `insights`: Seven days including today in UTC, collected event counts, partial
  collection notices, empty state and explicit retry after errors.
- `pull-requests`: Recorded merged PRs and separate commit reports, pagination,
  snapshot consistency and explicit Editor-only Rebuild / Continue rebuild.
- `refusal`: Denied reads hide cached section data, explain that the section is
  unavailable and stop further reads. Switching sections or Board / Summary
  does not restart refused reads.

## How to get to it (user POV)

- Open a Factory project with beta availability and choose Summary. KPIs opens
  by default; choose Insights or Pull requests in Summary sections.
- Open a project URL with `tab=summary` and optional `section=kpis`,
  `section=insights` or `section=prs`. Unknown sections fall back to KPIs.
- On a phone, choose Summary, tap the search button (labeled **Search tickets**),
  and enter a query to open matching Board results. Returning to Summary keeps
  its remembered section.
- Choose Board to return to tickets. Summary remembers its section in the URL.

## Driving it with the repro environment

Preconditions: A Factory-enabled server and a project with beta availability;
Viewers can read, while Editors can explicitly rebuild recorded PR lists.

- Navigation and direct entry: `web/src/projectHome/FactoryTicketBoard.test.tsx`
  covers lazy section reads, retained window/details, URL state, Viewer/Editor
  controls, insight polling/refusal and feature gates.
- KPI values: `web/src/projectHome/FactoryProjectKpiValues.test.tsx` covers
  value states, refresh, window changes and persistent refusal handling.
- Pull requests: `web/src/projectHome/FactoryProjectPrMetrics.test.tsx` covers
  pagination, snapshot replacement, refusal races and bounded rebuild controls.
- In the full styled app against a real backend, choose Summary and visit all
  three sections. Change the KPI window and expand Daily values, then switch
  sections and back; both selections remain. Reload a section link to confirm
  it opens directly. At a narrow window width, navigation stays above content.

## Gotchas

- Summary reads recorded data; opening a section does not rebuild PR metrics.
- KPI values exclude today; insights include today in UTC. Commit counts are
  separate caller-reported records and are not attributed to individual PRs.
- After access is restored, reload the page to check again. Insights also
  checks again when the project view is unmounted and reopened; KPI and PR
  refusals persist for the lifetime of the page's per-project cache.
- Saving definitions requires the saved base revision. Conflicts and failed
  reloads keep the draft; copy changes before **Discard draft and reload**.
  Unreadable saved definitions are preserved and cannot be replaced by the UI.
  Spend retains its existing toolbar action.
