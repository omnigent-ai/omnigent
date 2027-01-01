# Factory ticket activity order

A ticket's Activity heading has a Sort menu that lists the timeline oldest first
(the default) or newest first. The choice is saved in this browser and applies to
every ticket until it changes.

## Sub-features

- `oldest-first`: the default. Earlier history loads above the list as the reader scrolls up.
- `newest-first`: the latest entry is at the top and earlier history loads below the list.
  Agent-note folds and description-edit groups list their entries newest first too.
- `unread-boundary`: newest first, the Unread divider sits below the oldest unread entry.
- `remembered`: the order survives reloads and applies to other tickets and projects.
- `legacy-server`: a server without newest-first event paging shows no Sort menu and
  lists oldest first, whatever is saved.

## How to get to it (user POV)

Open a ticket from the Factory board or its direct link. In the ticket panel (narrow,
wide or expanded), find Activity below the description and choose **Sort activity** →
**Newest first** or **Oldest first**. Phones show the same menu in the ticket view.

## Driving it with the repro environment

Preconditions: Enable `factory` in the server's `OMNIGENT_FEATURES` and Factory on the
project. Create a ticket and add more than 50 comments, so the activity has more than
one page.

1. Open the ticket. Activity lists oldest first and ends at the newest comment.
2. Choose **Sort activity** → **Newest first**. The newest comment is directly below the
   heading. Scroll down; earlier comments load at the bottom, ending with the ticket's
   first activity.
3. Reload, or open another ticket. Activity is still newest first. Choose
   **Oldest first** to return to the default.

`web/src/projectHome/FactorySmokeJourneys.test.tsx` ("sorts activity newest first, loads
earlier history below it and remembers the order") covers the order, loader placement,
unread boundary and persistence; "loads older entries on a forward-only server without
reverse paging" covers the legacy server.

## Gotchas

The order is per browser, not per account or per ticket. A link to an entry
(`?event=`) still scrolls to and highlights it in either order. The comment box stays
below the activity in both orders, so a comment posted newest first appears at the
top of the list, away from the box.
Newest first, new activity arriving while you read older entries keeps those
entries in place; it shows up in view only while the top of the list is visible.
