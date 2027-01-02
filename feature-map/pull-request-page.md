# Pull request page

The new pull request page shows one pull request in a tab of the tabs sidebar,
with Overview, Commits and Changes tabs. Overview shows the description, checks,
reviewers, labels and the merge area, then Activity, which holds the
conversation and its comment box. Commits shows only where the commits can be
read. It reads and changes the pull request through the session's host. It is behind `pull_requests_v2`, which is
off by default. This file maps how the page recovers from a host that doesn't
answer, how a pending review is finished or discarded, and the commit history.

## Sub-features

- `host-recovery`: Before the pull request has loaded, a session's machine
  that reconnects shows **Reconnecting to this session’s machine…**. One that
  doesn't answer shows **Can’t reach this session’s machine** and a **Check
  again** button. After the machine comes back online, the page shows
  **Checking this repository** until the machine can reach GitHub. After the
  pull request has loaded, the page keeps showing it, with the notice **Can’t
  reach this session’s machine right now. Showing what was loaded before.**
- `activity-add-comment`: Activity opens with an **Add a comment** button where
  a new comment will show: under its toolbar newest first, after the timeline
  oldest first. It runs ⌘K's **Add a comment**, which opens the box pinned below
  Overview and puts the caret in it; the page has no other comment box. It's
  disabled while that box can't open, such as during a close or reopen.
  In the box, `:` and two or more letters of a name list GitHub's emoji, and
  a pick writes `:name:`. Control+Space lists `@`, `#` or `:` suggestions
  again for the word at the caret, even after Escape closed them. On macOS,
  Control+Space may switch the input source first, when that shortcut is on.
- `recent-labels`: The label picker lists the labels this user added recently in
  the repository first, under **Recent**, from this device. They show as soon
  as the picker opens, with **Loading the rest of the labels…** while GitHub's
  list loads, and stay usable when that list can't be read.
- `recent-reviewers`: Before anything is typed, the reviewer picker lists under
  **Recent** the people this user requested reviews from on this device, then
  those asked on the same author's other PRs that the app has read. Each Recent
  row has an X, **Remove <login> from recent**, shown on hover, on the
  highlighted row and on focus. Tab from the filter reaches it, and Enter or
  Space presses it. Delete removes the highlighted Recent row. Removing someone
  neither requests nor withdraws a review, and keeps them out of Recent in the
  organization until this user requests a review from them again.
- `comment-recovery`: A comment box, in Overview's Activity or on a line in
  Changes, whose review was started but whose comment wasn't added, says
  **Your review was started, but this comment wasn’t added.** Its **Add to review** button sends the comment again. If the review
  is no longer pending, the box says so and offers **Use for a new comment**,
  which keeps the text.
- `finish-review`: With a pending review, the **Review** button reads **Finish
  review · N**, where N is the number of pending comments. It opens the menu
  that submits the review. ⌘K lists **Finish review…**. While a change to the
  review isn't confirmed, the button reads **Review unconfirmed**, and the
  review can't be submitted.
- `discard-review`: The Review menu offers **Discard review…**, and ⌘K offers
  **Discard pending review…**. Both ask **Discard your pending review?**, with
  the number of comments to delete, before **Discard review** deletes them. The
  Review button reads **Discarding review…** until GitHub answers. Where the
  number of comments is unknown, both are off. Only ⌘K gives the reason
  **Discard it on GitHub.**
- `commit-history`: The Commits tab shows a History header with the number of
  commits, and names the limit when the read reached it. **Find commits**
  filters by title, author or commit SHA. Each commit shows as a card on a
  timeline. A card opens the commit's changes; ⌘-click opens them in a new tab.
  A pull request with no commits shows **No commits**. The tab is not shown
  where no read path for commits is available.
- `header-account`: The header's top-right corner names the GitHub account that
  changes to the pull request use, as **@login**. Hovering shows **Changes as
  @login**. While the pull request's own read loads, or where the host names no
  account, it shows **Account unknown**. Where the host offers more than one
  account, it is a menu headed **For owner/repo on this session’s host**. Its
  choice applies to that repository for every session on the host. The menu
  waits while a change to the repository is unconfirmed.
- `sub-agent-pull-request`: A pull request that only one of the session's
  sub-agents links, opened from the session's Pull Requests list, shows
  **<sub-agent> linked this pull request.** in place of its details. The
  session's host doesn't read a pull request the session doesn't link.
  **Open <sub-agent>** opens that sub-agent's session, where the pull request
  shows in full, and **Open on GitHub** opens the pull request there. The list
  row's menu offers the same **Open <sub-agent>**.
- `changes-toolbar`: At 440 px and wider, the Changes tab's toolbar leads with its filters: the filter
  menu, the test-file toggle and **Collapse all files**, then a divider and the
  counts, so the buttons keep their place as the counts change. **Diff options** (the
  sliders button), find, the conversation arrows and the tree toggle stay at the
  right. There, **Diff options** opens a panel with segmented controls for **Diff layout**
  and **Sort changed files** and a **Wrap long lines** switch; the Diffs review adds a
  **Hide whitespace changes** switch, which a pull request's patch can't offer. Each
  control runs the same command as ⌘K, and the layout, whitespace and wrapping
  follow at once in every open review, tab, window and file viewer.
- `changes-viewed-filter`: The filter menu's **Show viewed files** row, on by default,
  shows how many files are viewed; turning it off hides them, and ⌘K offers the same
  as the **Viewed files** setting. A file marked viewed while it's off, one at a time
  or through ⌘K's **Mark all files as viewed**, stays listed, folded, until a filter
  changes.
- `changes-viewed-progress`: After the toolbar's filters, the Changes tab shows how
  many of the pull request's files are viewed, in place of its file count: a ring
  that fills as files are marked **Viewed**, and **3 / 6 viewed**. It counts every file whatever the
  filters show, except one whose changes can never be compared, and adds **· 4 shown**
  while filters or a search list fewer. It reads to assistive tech as **3 of 6 files
  viewed**. The tabs sidebar's Diffs review (`workspace_sidebar_v2`) shows the same; a
  review without viewed marks, such as a stack's, keeps **6 files**.
- `changes-narrow-toolbar`: With `pull_requests_v2` on, a Changes or Diffs review under
  440 px wide keeps only its counts, **Diff options**, find, the conversation arrows
  and the tree toggle in its toolbar. **Diff options** lists the filters (languages,
  test files, generated, viewed and owned files, **Clear filters**), then the whitespace and
  collapse toggles, sorting and **Wrap long lines**, and lights up while any of them
  is on. ⌘K's **Filter changed files** opens it. With the flag off, the narrow toolbar
  keeps its filter button and **More view options** menu.

- `merge-commit-message`: The merge dialog, for **Create a merge commit** or
  **Squash and merge**, shows **Commit title** and **Commit description**,
  filled with GitHub's own default for that method. Each method keeps its own
  edits. Only a field changed from GitHub's default is sent; an emptied
  description is sent empty. A blank title says **Enter a commit title.** and
  holds Merge. **Rebase and merge** shows no message. A host too old to send a
  chosen message shows neither field, and the merge uses GitHub's default.

- `chat-link-menu`: A pull request link in chat opens a menu that links it to
  the session, opens it in a tab of the workspace sidebar or on GitHub, copies
  its link or number, or removes it from the session once linked there; ⌘K offers
  the same while the link has focus. See
  `chat-link-menu` in [Pull request conversations](./pull-request-conversations.md).

## How to get to it (user POV)

- `tabs-sidebar`: Start the server with
  `OMNIGENT_FEATURES=workspace_sidebar_v2,pull_requests_v2`, in a desktop app
  or a desktop browser. Open a session whose host serves the pull request
  methods. Choose **New tab → Pull Requests** in the workspace sidebar, then
  select a pull request. It opens in a tab of its own. A session with one pull
  request, linked or found on its branch, opens it directly. Its header's back
  arrow shows the list, which then stays the list, also after a reload.
- `composer-desktop`: With the same flags, click the desktop composer's pull
  request link. The session's only pull request opens in its own tab.
- `command-palette`: With the same flags, ⌘K → **Show all pull requests**
  selects the session's Pull Requests tab, or opens one. Select a pull request
  from that list.

Without both flags, or on a host that doesn't serve the pull request methods,
the same entry points show the classic panel. See
[Pull request conversations](./pull-request-conversations.md).

## Driving it with the repro environment

Preconditions: Build this checkout and launch the isolated instance with
[Verify Omnigent](skills/verify-omnigent/SKILL.md), with
`OMNIGENT_FEATURES=workspace_sidebar_v2,pull_requests_v2`. Finish, Discard and
comment recovery need a disposable GitHub pull request and a signed-in host
account.

No E2E test drives the page yet. For each sub-feature, the tests named first
cover its logic, but not every label in this file or the Discard dialog. The
manual steps after them check the labels.

- `host-recovery`: `web/src/newPullRequestPage/shell/PullRequestPanel.test.tsx`.
  Manually, stop the session's host, then open or reload the page. Confirm the
  reconnecting and **Can’t reach this session’s machine** states. Start the
  host again and choose **Check again**. The pull request shows. Then stop the
  host while the pull request shows: it stays, with the **Showing what was
  loaded before** notice.
- `recent-reviewers`: `web/src/lib/requestedReviewers.test.ts` and
  `web/src/newPullRequestPage/shell/PullRequestReviewers.recent.test.tsx`.
  Manually, request a review from someone, then open the picker on another PR
  in the organization. They show under **Recent**. Press Tab to reach their X
  and press Enter. They're gone from Recent, no review change is sent, and they
  stay gone on the next PR.
- `comment-recovery`: `web/src/pullRequestReviews/pendingComposer.test.ts` and
  `web/src/pullRequestReviews/usePendingReview.host.test.tsx`.
- `finish-review`: `web/src/pullRequestReviews/usePendingFinish.hosts.test.tsx`
  and `web/src/pullRequestReviews/useReviewSubmit.host.test.tsx`. Manually,
  choose **Start a review** on a line comment, then add a second comment.
  Confirm **Finish review · 2**. Submit it and confirm one review on GitHub.
- `discard-review`: `web/src/pullRequestReviews/pendingReviewChanges.host.test.tsx`
  (“lets the owner delete a draft and discard the review”) and
  `web/src/pullRequestReviews/usePendingFinish.hosts.test.tsx`. Manually, start
  a review with one comment, open the **Review** menu and choose **Discard
  review…**. Confirm the dialog names one comment. Choose **Discard review** and
  confirm that GitHub shows no pending review.
- `commit-history`:
  `web/src/pullRequestCommitHistory/PullRequestCommitHistory.test.tsx`.
  Manually, open Commits, type part of a commit SHA in **Find commits**, and
  open the matching card. Its changes show.
- `changes-toolbar`: `web/src/components/diff-review/DiffReview.test.tsx`,
  `web/src/components/diff-review/DiffReviewToolbar.test.tsx`,
  `web/src/lib/fileViewPreferences.test.ts`, `web/src/shell/FileViewer.test.tsx`,
  `tests/e2e_ui/github/test_new_pull_request_page.py` and
  `tests/e2e_ui/sessions/test_workspace_sidebar_v2.py`. Manually, open Changes and
  confirm the filter, test-file and collapse buttons lead the toolbar before a
  divider. Open **Diff options**, choose **Side by side**: the diff splits and the
  panel stays open, and a second tab on the same review follows at once.
- `changes-viewed-filter`: `web/src/components/diff-review/DiffReview.test.tsx`,
  `web/src/components/diff-review/diffReviewModel.test.ts`,
  `web/src/components/diff-review/diffReviewCommands.test.ts` and
  `tests/e2e_ui/files/test_diffs_review.py`. Manually, mark a file **Viewed**, then
  turn off **Show viewed files** in the filter menu: the file leaves the list and
  the count notes how many are shown. Mark another file: it folds but stays until
  a filter changes.
- `changes-viewed-progress`: `web/src/components/diff-review/DiffReview.test.tsx`,
  `web/src/components/diff-review/viewedFiles.test.ts`,
  `tests/e2e_ui/github/test_new_pull_request_page.py` and
  `tests/e2e_ui/files/test_diffs_review.py`. Manually, open Changes and mark a file
  **Viewed**: the ring after the toolbar's filters fills by one file's share and the
  count goes up by one. Choose **Skip test files**: the count stays and notes how many are
  shown.
- `header-account`: unit tests only, in
  `web/src/pullRequestPage/PullRequestAccountTrigger.test.tsx` and the header's
  account tests in `web/src/newPullRequestPage/shell/PullRequestPanel.test.tsx`.
  Manually, open a pull request and confirm the top-right **@login** matches the
  account `gh` uses for that repository on the session's host.
- `merge-commit-message`: `web/src/newPullRequestPage/shell/PullRequestMerge.test.tsx`
  (“the merge commit message”), `tests/runner/test_github_merge.py` and
  `tests/host/test_workspace_pull_requests.py`. Manually, on a disposable pull
  request that is ready to merge, open the merge dialog with **Squash and merge**.
  Confirm the title reads like GitHub's (**<title> (#N)**). Change it, merge, and
  confirm the commit on the base branch has the new title.
- `chat-link-menu`: see [Pull request conversations](./pull-request-conversations.md).

The flag's default is covered by
`tests/server/test_feature_flags.py::test_pull_requests_v2_is_opt_in_and_does_not_follow_workspace_sidebar_v2`.

## Gotchas

- `pull_requests_v2` shows the page only in the tabs sidebar, so it also needs
  `workspace_sidebar_v2`. The flag doesn't turn on the sidebar.
- While the page asks whether the session's host serves the pull request
  methods, it shows nothing. A host that doesn't serve them shows the classic
  panel, which is a different surface.
- Each control shows only where the host serves its method. A missing control
  can be a host without that method, not a bug.
- Discard deletes the review's comments on GitHub. They can't be recovered.
  Use a disposable pull request.
